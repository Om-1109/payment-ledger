"""The Redis token bucket (``ledger/ratelimit.py``) against a real Redis 7.

**Why these timing tests can't flake:** the bucket refills by Redis's clock.
Instead of assuming how long a sleep or a loop took, each test reads Redis
``TIME`` just before and after the calls it checks, and computes the allowed
range from those measurements. A slow CI runner or WSL2 makes the measured
window longer, and the bounds move with it. The tests fail only if the
bucket's arithmetic is wrong. Sleeps exist only to make sure *some* refill
happens.
"""

import math
import threading
import time
import uuid
from collections.abc import Iterator

import pytest
import redis

from ledger.config import Settings
from ledger.ratelimit import MICRO, UNITS_PER_TOKEN, BucketLimit, Decision, TokenBucket, make_redis
from tests.integration.broken_redis import SilentServer, dead_redis_url

MAX_CALLS = 100_000  # safety stop for drain loops


@pytest.fixture
def client(redis_url: str) -> Iterator[redis.Redis]:
    r = make_redis(Settings(database_url="unused", redis_url=redis_url, redis_timeout_ms=2_000))
    yield r
    r.close()


def now_us(r: redis.Redis) -> int:
    seconds, micros = r.time()
    return int(seconds) * MICRO + int(micros)


def tokens_for(rate: int, window_us: int) -> float:
    return rate * window_us / MICRO


def drain(r: redis.Redis, bucket: TokenBucket, name: str) -> tuple[int, Decision, int, int]:
    """Take until refused. Returns (allowed, the refusal, TIME before it, TIME after it)."""
    for allowed in range(MAX_CALLS):
        before = now_us(r)
        decision = bucket.take(name)
        after = now_us(r)
        if not decision.allowed:
            return allowed, decision, before, after
    raise AssertionError("bucket never ran out")


def fresh() -> str:
    return f"test-{uuid.uuid4()}"


# ------------------------------------------------------------------ burst and refill


def test_a_full_bucket_allows_a_burst_of_capacity_then_refuses(client: redis.Redis) -> None:
    bucket = TokenBucket(client, BucketLimit.per_second(20, 1))
    start = now_us(client)
    allowed, refused, _, end = drain(client, bucket, fresh())

    # Exactly 20, plus whatever refilled while we were draining (1/s: ~0).
    assert 20 <= allowed <= 20 + math.floor(tokens_for(1, end - start))
    assert refused.remaining == 0
    # One token at 1/s is at most 1 s away, and never "now".
    assert 0 < refused.retry_after_us <= 1 * MICRO
    assert refused.retry_after_s == 1


def test_tokens_come_back_at_the_refill_rate(client: redis.Redis) -> None:
    capacity, rate = 50, 10
    bucket = TokenBucket(client, BucketLimit.per_second(capacity, rate))
    name = fresh()
    # Phase 1: empty the bucket. Its stored timestamp is the time of the
    # refused call, somewhere in [empty_from, empty_to].
    _, _, empty_from, empty_to = drain(client, bucket, name)

    time.sleep(0.3)  # >= 3 tokens at 10/s, so the lower bound below is >= 3

    # Phase 2: count what came back.
    start = now_us(client)
    refilled, _, _, end = drain(client, bucket, name)

    # At least: everything that accrued between the bucket's timestamp (at the
    # latest `empty_to`) and the start of phase 2.
    lower = min(capacity, math.floor(tokens_for(rate, start - empty_to)))
    # At most: everything that could accrue from the earliest possible
    # timestamp to the end of phase 2, plus a fraction of a token left over.
    upper = min(capacity, math.floor(tokens_for(rate, end - empty_from) + 1))
    assert lower >= 3
    assert lower <= refilled <= upper, (lower, refilled, upper)


def test_an_idle_bucket_never_holds_more_than_capacity(client: redis.Redis) -> None:
    bucket = TokenBucket(client, BucketLimit.per_second(3, 100))
    name = fresh()
    bucket.take(name)
    time.sleep(0.2)  # worth 20 tokens at 100/s; the bucket must stop at 3

    assert bucket.take(name).remaining == 2  # 3 (capped) - 1
    stored = int(client.hget(bucket.key(name), "tokens") or 0)
    assert stored <= 3 * UNITS_PER_TOKEN


def test_buckets_are_per_name(client: redis.Redis) -> None:
    bucket = TokenBucket(client, BucketLimit.per_second(2, 1))
    a, b = fresh(), fresh()
    drain(client, bucket, a)
    assert bucket.take(b) == Decision(allowed=True, remaining=1, retry_after_us=0)


# ------------------------------------------------------------------ per-call limits, per minute

DEMO = BucketLimit(burst=10, refill_per_min=6)  # the public demo merchant (Week 4 D4)


def stored_state(r: redis.Redis, bucket: TokenBucket, name: str) -> tuple[int, int]:
    tokens, ts = r.hmget(bucket.key(name), ["tokens", "ts"])
    assert tokens is not None and ts is not None
    return int(tokens), int(ts)


def test_a_per_call_limit_replaces_the_default(client: redis.Redis) -> None:
    bucket = TokenBucket(client, BucketLimit.per_second(20, 10))
    name = fresh()
    start = now_us(client)
    allowed = 0
    while (decision := bucket.take(name, limit=DEMO)).allowed:
        allowed += 1
        assert allowed <= DEMO.burst + 1, "the default burst (20) was used"
    end = now_us(client)

    # 6/min: one token per 10 s, so nothing refills while draining.
    assert allowed == DEMO.burst
    # The next token is 10 s after the bucket's last refill, minus what has
    # accrued since; Retry-After rounds up to whole seconds.
    assert 10 * MICRO - (end - start) <= decision.retry_after_us <= 10 * MICRO
    assert decision.retry_after_s == 10


def test_a_per_minute_rate_refills_exactly_with_no_rounding_loss(client: redis.Redis) -> None:
    """At 6/min a token takes 10 s, so between two calls a fraction of a token
    accrues. In units it is an exact integer: rate x elapsed microseconds, with
    nothing dropped to rounding, call after call."""
    bucket = TokenBucket(client, DEMO)
    name = fresh()
    drain(client, bucket, name)
    tokens, ts = stored_state(client, bucket, name)
    for _ in range(5):
        time.sleep(0.02)
        assert not bucket.take(name).allowed  # still far below one token
        new_tokens, new_ts = stored_state(client, bucket, name)
        assert new_tokens == tokens + (new_ts - ts) * DEMO.refill_per_min
        tokens, ts = new_tokens, new_ts


def test_a_lower_burst_caps_what_is_left_at_once(client: redis.Redis) -> None:
    """A merchant's limit changes between two requests: the bucket keeps its
    tokens but never more than the new burst."""
    bucket = TokenBucket(client, BucketLimit.per_second(20, 10))
    name = fresh()
    assert bucket.take(name).remaining == 19
    assert bucket.take(name, limit=BucketLimit(3, 6)).remaining == 2  # min(3, ~19) - 1


def test_an_idle_slow_bucket_expires_after_its_own_fill_time(client: redis.Redis) -> None:
    bucket = TokenBucket(client, BucketLimit.per_second(20, 10))
    name = fresh()
    bucket.take(name, limit=DEMO)
    ttl_ms = client.pttl(bucket.key(name))
    # 10 tokens at 6/min = 100 s to fill, + 1 s margin; not the default's 2 s.
    assert 99_000 < ttl_ms <= 101_000


def test_buckets_use_their_own_key_prefix(client: redis.Redis) -> None:
    """Week 3 stored micro-tokens under rl:. The new unit lives under rl2:, so
    the two versions never read each other's buckets during a deploy."""
    bucket = TokenBucket(client, DEMO)
    name = fresh()
    bucket.take(name)
    assert bucket.key(name) == f"rl2:{name}"
    assert client.exists(f"rl2:{name}") == 1
    assert client.exists(f"rl:{name}") == 0


# ------------------------------------------------------------------ housekeeping


def test_an_idle_bucket_expires(client: redis.Redis) -> None:
    """Expired == full, so the key only needs to live until it would be full."""
    bucket = TokenBucket(client, BucketLimit.per_second(20, 10))
    name = fresh()
    bucket.take(name)
    ttl_ms = client.pttl(bucket.key(name))
    assert 0 < ttl_ms <= 2_000 + 1_000  # 20 / 10 per s = 2 s to fill, + 1 s margin


def test_the_script_is_reloaded_after_redis_forgets_it(client: redis.Redis) -> None:
    """EVALSHA fails with NOSCRIPT after a restart or SCRIPT FLUSH; we resend it."""
    bucket = TokenBucket(client, BucketLimit.per_second(5, 1))
    name = fresh()
    assert bucket.take(name).remaining == 4
    client.script_flush()
    assert bucket.take(name).remaining == 3


def test_the_timestamp_is_stored_exactly(client: redis.Redis) -> None:
    """Lua's default number formatting keeps 14 digits; a microsecond time has 16."""
    bucket = TokenBucket(client, BucketLimit.per_second(5, 1))
    name = fresh()
    before = now_us(client)
    bucket.take(name)
    after = now_us(client)
    ts = client.hget(bucket.key(name), "ts")
    assert ts is not None and ts.isdigit()  # no "1.79e+15"
    assert before <= int(ts) <= after


# ------------------------------------------------------------------ atomicity


def test_parallel_takes_never_overspend_the_bucket(client: redis.Redis) -> None:
    """100 threads hit a 20-token bucket at once. If read-refill-take-write
    weren't one atomic step, several threads would see the same tokens and
    more than 20 would get through."""
    threads_n = 100
    bucket = TokenBucket(client, BucketLimit.per_second(20, 1))
    name = fresh()
    barrier = threading.Barrier(threads_n)
    results: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait(30)
        decision = bucket.take(name)
        with lock:
            results.append(decision.allowed)

    start = now_us(client)
    threads = [threading.Thread(target=worker) for _ in range(threads_n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    end = now_us(client)

    assert len(results) == threads_n
    allowed = sum(results)
    assert 20 <= allowed <= 20 + math.floor(tokens_for(1, end - start)), allowed


# ------------------------------------------------------------------ Redis trouble


def test_a_hung_redis_fails_fast_and_is_tried_once() -> None:
    server = SilentServer()
    try:
        settings = Settings(
            database_url="unused",
            redis_url=server.url,
            redis_timeout_ms=50,
        )
        bucket = TokenBucket(make_redis(settings), BucketLimit.per_second(5, 1))

        started = time.monotonic()
        with pytest.raises(redis.TimeoutError):
            bucket.take(fresh())
        elapsed = time.monotonic() - started

        # 50 ms budget; 1 s is generous for any runner and still far below
        # "hang". The real proof of "no retries" is the connection count.
        assert elapsed < 1.0, elapsed
        time.sleep(0.2)  # let the accept loop record any late connection
        assert server.connections == 1
    finally:
        server.close()


def test_a_dead_redis_fails_fast() -> None:
    settings = Settings(database_url="unused", redis_url=dead_redis_url())
    bucket = TokenBucket(make_redis(settings), BucketLimit.per_second(5, 1))

    started = time.monotonic()
    with pytest.raises(redis.ConnectionError):
        bucket.take(fresh())
    assert time.monotonic() - started < 1.0
