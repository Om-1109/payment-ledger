"""Per-merchant rate limiting on every /v1 request (Week 3 step 8, ADR 0005).

**Where it runs:** ``enforce_rate_limit`` is a router dependency next to
``REQUIRE_MERCHANT``. It takes ``MerchantDep``, so FastAPI always runs auth
first, whatever order the dependencies are listed in. Request order:

    auth -> rate limit -> body validation -> write transaction

A 429 is raised before the handler runs, so it never claims an idempotency
key and is never stored as a replayable response (D4). GETs, replays and
invalid bodies all take a token: each one costs us a request's work.

**One bucket per merchant**, not per API key: rotating or adding keys must
not give a merchant a second budget. Its size and refill are the merchant's
own if it has a ``merchant_rate_limits`` row (read by auth, in the same
query as the key), else the global ``RATE_LIMIT_*`` default.

**Fail open (D3):** if Redis errors or times out, the request is allowed and
a warning is logged. Rate limiting protects capacity, not correctness:
Postgres already guarantees no double charge. Only ``redis.RedisError`` is
caught; a bug of ours still surfaces as a 500.

**Throttled warning:** during an outage every request fails open. One log
line per request would flood the logs exactly when someone is reading them,
so at most one warning per ``interval_s`` per process, and the next one says
how many were suppressed.
"""

import logging
import threading
import time
from collections.abc import Callable
from typing import Protocol

import redis
from fastapi import Depends, Request
from prometheus_client import Counter

from ledger.api.auth import MerchantDep
from ledger.ratelimit import BucketLimit, Decision
from ledger.services.errors import RateLimited

logger = logging.getLogger(__name__)

WARNING_INTERVAL_S = 10.0


class WarningThrottle:
    """Allow one event per ``interval_s``; count the ones suppressed in between.

    ``clock`` is injectable so tests don't sleep. Thread-safe: sync endpoints
    run on a thread pool, so many requests can fail open at the same moment.
    """

    def __init__(
        self,
        interval_s: float = WARNING_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.interval_s = interval_s
        self._clock = clock
        self._lock = threading.Lock()
        self._last: float | None = None  # when the last event was let through
        self._suppressed = 0

    def check(self) -> int | None:
        """``None``: stay quiet. Otherwise: log now; the value is how many
        events were suppressed since the last one that was let through."""
        with self._lock:
            now = self._clock()
            if self._last is not None and now - self._last < self.interval_s:
                self._suppressed += 1
                return None
            suppressed, self._suppressed, self._last = self._suppressed, 0, now
            return suppressed


class Bucket(Protocol):
    """What ``RateLimiter`` needs: ``TokenBucket``, or a test's stand-in.
    Declared so stand-ins are type-checked against the real signature."""

    def take(self, name: str, cost: int = 1, limit: BucketLimit | None = None) -> Decision: ...


class RateLimiter:
    def __init__(
        self,
        bucket: Bucket,
        throttle: WarningThrottle | None = None,
        fail_open_counter: Counter | None = None,
    ) -> None:
        self.bucket = bucket
        self.throttle = throttle or WarningThrottle()
        # Counts every fail-open, unlike the throttled log (Week 4, ADR 0006).
        self.fail_open_counter = fail_open_counter

    def check(self, merchant_key: str, limit: BucketLimit | None = None) -> None:
        """Raise ``RateLimited`` if the bucket is empty. Fail open on Redis errors.
        ``limit``: the merchant's own; None = the bucket's default."""
        try:
            decision = self.bucket.take(merchant_key, limit=limit)
        except redis.RedisError as exc:
            if self.fail_open_counter is not None:
                self.fail_open_counter.inc()
            self._warn_fail_open(exc)
            return
        if not decision.allowed:
            raise RateLimited(
                "rate limit exceeded, retry later", retry_after_s=decision.retry_after_s
            )

    def _warn_fail_open(self, exc: redis.RedisError) -> None:
        suppressed = self.throttle.check()
        if suppressed is None:
            return
        message = f"Redis unavailable, rate limit not applied ({type(exc).__name__})"
        if suppressed:
            message += f"; {suppressed} similar warnings suppressed since the last one"
        logger.warning(message)


def enforce_rate_limit(request: Request, merchant: MerchantDep) -> None:
    """Router dependency. A sync ``def``, so the blocking Redis call runs on
    the thread pool, not the event loop."""
    limiter: RateLimiter | None = request.app.state.rate_limiter
    if limiter is not None:  # None: RATE_LIMIT_ENABLED=false
        limiter.check(str(merchant.merchant_id), merchant.rate_limit)


RATE_LIMIT = Depends(enforce_rate_limit)
