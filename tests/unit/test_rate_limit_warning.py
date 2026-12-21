"""The fail-open path and its throttled warning (no Redis, no app).

The throttle takes an injectable clock, so "10 s later" is one assignment,
not a 10 s sleep.
"""

import logging
import threading

import pytest
import redis

from ledger.api.ratelimit import RateLimiter, WarningThrottle
from ledger.ratelimit import BucketLimit, Decision
from ledger.services.errors import RateLimited

LOGGER = "ledger.api.ratelimit"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class StubBucket:
    """Stands in for ``TokenBucket``: returns a fixed decision or raises."""

    def __init__(self, result: Decision | Exception) -> None:
        self.result = result
        self.calls = 0

    def take(self, name: str, cost: int = 1, limit: BucketLimit | None = None) -> Decision:
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def limiter(result: Decision | Exception, clock: FakeClock) -> RateLimiter:
    return RateLimiter(StubBucket(result), WarningThrottle(10.0, clock))  # type: ignore[arg-type]


def warnings_logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


# ------------------------------------------------------------------ the throttle


def test_first_event_passes_then_quiet_for_the_interval() -> None:
    clock = FakeClock()
    throttle = WarningThrottle(10.0, clock)
    assert throttle.check() == 0
    for _ in range(1_000):
        clock.now += 0.009  # 9 s in total: still inside the window
        assert throttle.check() is None


def test_after_the_interval_the_next_event_reports_what_was_suppressed() -> None:
    clock = FakeClock()
    throttle = WarningThrottle(10.0, clock)
    throttle.check()
    for _ in range(1_234):
        throttle.check()
    clock.now += 10.0
    assert throttle.check() == 1_234
    # The count starts again from zero.
    throttle.check()
    clock.now += 10.0
    assert throttle.check() == 1


def test_the_throttle_is_thread_safe() -> None:
    """8 threads x 1,000 events with a frozen clock: exactly one gets through,
    and none of the other 7,999 is lost from the count."""
    clock = FakeClock()
    throttle = WarningThrottle(10.0, clock)
    barrier = threading.Barrier(8)
    passed: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait(10)
        for _ in range(1_000):
            result = throttle.check()
            if result is not None:
                with lock:
                    passed.append(result)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert passed == [0]
    clock.now += 10.0
    assert throttle.check() == 7_999


# ------------------------------------------------------------------ the limiter


def test_an_empty_bucket_raises_rate_limited_with_its_wait() -> None:
    lim = limiter(Decision(False, 0, 1_500_000), FakeClock())
    with pytest.raises(RateLimited) as info:
        lim.check("m")
    assert info.value.retry_after_s == 2  # 1.5 s, rounded up


def test_an_allowed_request_passes() -> None:
    limiter(Decision(True, 4, 0), FakeClock()).check("m")


@pytest.mark.parametrize(
    "error",
    [redis.ConnectionError("refused"), redis.TimeoutError("slow"), redis.ResponseError("oom")],
    ids=["connection", "timeout", "response"],
)
def test_redis_errors_fail_open_with_one_throttled_warning(
    error: redis.RedisError, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FakeClock()
    lim = limiter(error, clock)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for _ in range(50):
            lim.check("m")  # no exception: allowed
        clock.now += 10.0
        lim.check("m")

    first, second = warnings_logged(caplog)
    name = type(error).__name__
    assert first == f"Redis unavailable, rate limit not applied ({name})"
    assert second.endswith(f"({name}); 49 similar warnings suppressed since the last one")


def test_other_errors_are_not_swallowed() -> None:
    """Only Redis errors fail open: our own bugs must still be a 500."""
    lim = limiter(ValueError("bug"), FakeClock())
    with pytest.raises(ValueError):
        lim.check("m")
