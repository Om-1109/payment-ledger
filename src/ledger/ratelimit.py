"""Per-merchant rate limiting: a token bucket kept in Redis (Week 3, D3/D4).

Not wired into requests yet: Week 3 step 8 does that, after auth and before
the DB transaction, and decides what happens when Redis is down (fail open,
ADR 0005). Here: the bucket itself, and a Redis client that fails fast.

**Token bucket:** each merchant has a bucket of ``capacity`` tokens that
refills at ``refill_per_s`` tokens per second. A request takes one token; an
empty bucket means "wait". ``capacity`` is the largest burst allowed,
``refill_per_s`` the sustained rate.

**Why a Lua script:** reading the bucket, refilling it, taking a token and
writing it back must be one atomic step. Done as separate commands from
Python, two requests could both read "1 token left" and both be allowed. Redis
runs a script to completion before running any other command, so it is atomic
without locks.

**Why Redis TIME:** the script asks Redis for the time. With several app
servers, their clocks differ slightly; if each used its own, one server's
"now" could be another's past and buckets would refill wrongly. One clock, the
Redis server's, avoids that.

**Why integers:** tokens are stored as integer *micro-tokens* (tokens x 10^6)
and time as integer microseconds. Lua numbers are doubles, which are exact for
integers up to 2^53, so every step of the arithmetic is exact (the same idea
as integer paise).
"""

import math
from dataclasses import dataclass

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from ledger.config import Settings

MICRO = 1_000_000

# KEYS[1] = bucket key. ARGV = capacity, refill per second, cost (whole tokens).
# Returns {allowed (1/0), whole tokens left, microseconds until `cost` tokens}.
BUCKET_LUA = """
local capacity = tonumber(ARGV[1]) * 1000000   -- micro-tokens
local rate = tonumber(ARGV[2])                  -- micro-tokens per microsecond
local cost = tonumber(ARGV[3]) * 1000000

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
return {allowed, math.floor(tokens / 1000000), wait_us}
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


class TokenBucket:
    def __init__(
        self, client: redis.Redis, *, capacity: int, refill_per_s: int, prefix: str = "rl:"
    ) -> None:
        if capacity < 1 or refill_per_s < 1:
            raise ValueError("capacity and refill_per_s must be >= 1")
        self.capacity = capacity
        self.refill_per_s = refill_per_s
        self._prefix = prefix
        # EVALSHA, re-sending the script with EVAL if Redis has forgotten it
        # (restart, SCRIPT FLUSH). Tested.
        self._script = client.register_script(BUCKET_LUA)

    def key(self, name: str) -> str:
        return self._prefix + name

    def take(self, name: str, cost: int = 1) -> Decision:
        """Take ``cost`` tokens from bucket ``name``. Raises ``redis.RedisError``
        if Redis is unreachable or slow (the caller decides what that means)."""
        allowed, remaining, wait_us = self._script(
            keys=[self.key(name)], args=[self.capacity, self.refill_per_s, cost]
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
