"""Per-merchant rate limiting: a token bucket kept in Redis (Week 3, D3/D4).

Not wired into requests yet: Week 3 step 8 does that, after auth and before
the DB transaction, and decides what happens when Redis is down (fail open,
ADR 0005). Here: the bucket itself, and a Redis client that fails fast.

**Token bucket:** each merchant has a bucket of ``burst`` tokens that
refills at ``refill_per_min`` tokens per minute. A request takes one token; an
empty bucket means "wait". ``burst`` is the largest burst allowed,
``refill_per_min`` the sustained rate. The limits are passed on every call
(``BucketLimit``), so each merchant can have its own (migration 0006); the
bucket's default is the global ``RATE_LIMIT_*`` setting.

**Why a Lua script:** reading the bucket, refilling it, taking a token and
writing it back must be one atomic step. Done as separate commands from
Python, two requests could both read "1 token left" and both be allowed. Redis
runs a script to completion before running any other command, so it is atomic
without locks.

**Why Redis TIME:** the script asks Redis for the time. With several app
servers, their clocks differ slightly; if each used its own, one server's
"now" could be another's past and buckets would refill wrongly. One clock, the
Redis server's, avoids that.

**Why integers:** time is in integer microseconds, and tokens in integer
*units* of 1/60,000,000 token (``UNITS_PER_TOKEN``). One unit is what a rate of
1 token per minute adds in 1 microsecond, so a rate of R per minute adds
exactly R units per microsecond: no fractions, whatever R is (6/min for the
demo merchant included). Lua numbers are doubles, exact for integers up to
2^53 (~9.0e15); the largest bucket is 100,000 tokens = 6.0e12 units, and a
refill never adds more than one bucket plus one rate's worth, so every step
of the arithmetic is exact (the same idea as integer paise).

**Key prefix ``rl2:``:** Week 3 stored micro-tokens under ``rl:``. During a
deploy the old and new versions both serve for a while; with separate
prefixes neither misreads the other's buckets. Old keys expire on their own
within their fill time.
"""

import math
from dataclasses import dataclass
from typing import Self

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from ledger.config import Settings
from ledger.models.merchant_rate_limit import MAX_BURST, MAX_REFILL_PER_MIN

MICRO = 1_000_000  # microseconds per second
UNITS_PER_TOKEN = 60 * MICRO  # 1 token/min adds exactly 1 unit per microsecond
KEY_PREFIX = "rl2:"  # Week 3 used "rl:" for micro-token buckets (see above)

# KEYS[1] = bucket key. ARGV = burst (tokens), refill per minute (tokens),
# cost (tokens). Tokens are kept in units (UNITS_PER_TOKEN per token), so the
# refill is exactly `refill per minute` units per microsecond.
# Returns {allowed (1/0), whole tokens left, microseconds until `cost` tokens}.
BUCKET_LUA = """
local unit = 60000000                           -- units per token
local capacity = tonumber(ARGV[1]) * unit       -- units
local rate = tonumber(ARGV[2])                  -- units per microsecond
local cost = tonumber(ARGV[3]) * unit

local t = redis.call('TIME')                    -- {seconds, microseconds}
local now = tonumber(t[1]) * 1000000 + tonumber(t[2])

local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then              -- new or expired: a full bucket
  tokens = capacity
  ts = now
end

local elapsed = now - ts
if elapsed < 0 then elapsed = 0 end             -- clock stepped back: no refill
local fill_time = math.ceil(capacity / rate)    -- longer than this = full anyway
if elapsed > fill_time then elapsed = fill_time end
-- min(): a lower burst than last time (the merchant's limit changed) caps
-- what is left at once.
tokens = math.min(capacity, tokens + elapsed * rate)

local allowed = 0
local wait_us = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  wait_us = math.ceil((cost - tokens) / rate)
end

-- '%.0f': Lua's default number-to-string keeps only 14 digits; a microsecond
-- timestamp has 16. This prints integers below 2^53 exactly.
redis.call('HSET', KEYS[1], 'tokens', string.format('%.0f', tokens),
           'ts', string.format('%.0f', now))
-- An idle bucket refills completely within fill_time; after that, an expired
-- key means the same as a full bucket, so idle merchants cost no memory.
redis.call('PEXPIRE', KEYS[1], math.ceil(fill_time / 1000) + 1000)
return {allowed, math.floor(tokens / unit), wait_us}
"""


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    remaining: int  # whole tokens left after this request
    retry_after_us: int  # 0 when allowed; else time until a token is available

    @property
    def retry_after_s(self) -> int:
        """For the HTTP ``Retry-After`` header: whole seconds, rounded up, at least 1."""
        return max(1, math.ceil(self.retry_after_us / MICRO)) if not self.allowed else 0


@dataclass(frozen=True, slots=True)
class BucketLimit:
    """A bucket's size and refill rate. Validated here as well as by the DB's
    CHECKs: the exactness argument above needs these bounds."""

    burst: int  # tokens: the largest burst
    refill_per_min: int  # tokens added per minute

    def __post_init__(self) -> None:
        if not 1 <= self.burst <= MAX_BURST:
            raise ValueError(f"burst must be 1..{MAX_BURST}, got {self.burst}")
        if not 1 <= self.refill_per_min <= MAX_REFILL_PER_MIN:
            raise ValueError(
                f"refill_per_min must be 1..{MAX_REFILL_PER_MIN}, got {self.refill_per_min}"
            )

    @classmethod
    def per_second(cls, burst: int, refill_per_s: int) -> Self:
        """From the global settings, which are per second (RATE_LIMIT_REFILL_PER_S)."""
        return cls(burst, refill_per_s * 60)


class TokenBucket:
    def __init__(
        self, client: redis.Redis, default: BucketLimit, *, prefix: str = KEY_PREFIX
    ) -> None:
        self.default = default
        self._prefix = prefix
        # EVALSHA, re-sending the script with EVAL if Redis has forgotten it
        # (restart, SCRIPT FLUSH). Tested.
        self._script = client.register_script(BUCKET_LUA)

    def key(self, name: str) -> str:
        return self._prefix + name

    def take(self, name: str, cost: int = 1, limit: BucketLimit | None = None) -> Decision:
        """Take ``cost`` tokens from bucket ``name`` under ``limit`` (default: the
        bucket's). Raises ``redis.RedisError`` if Redis is unreachable or slow
        (the caller decides what that means)."""
        limit = limit or self.default
        allowed, remaining, wait_us = self._script(
            keys=[self.key(name)], args=[limit.burst, limit.refill_per_min, cost]
        )
        return Decision(bool(allowed), int(remaining), int(wait_us))


def make_redis(settings: Settings) -> redis.Redis:
    """A client that gives up quickly.

    Timeouts: ``redis_timeout_ms`` for connecting and for each command.
    Retries off: redis-py retries 3 times with backoff by default, which during
    an outage would multiply the time every request spends waiting on Redis.
    """
    timeout_s = settings.redis_timeout_ms / 1000
    return redis.Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=timeout_s,
        socket_timeout=timeout_s,
        retry=Retry(NoBackoff(), retries=0),
    )
