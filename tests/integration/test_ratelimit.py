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
import socket
import threading
import time
import uuid
from collections.abc import Iterator

import pytest
import redis

from ledger.config import Settings
from ledger.ratelimit import MICRO, Decision, TokenBucket, make_redis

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
    bucket = TokenBucket(client, capacity=20, refill_per_s=1)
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
    bucket = TokenBucket(client, capacity=capacity, refill_per_s=rate)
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
    bucket = TokenBucket(client, capacity=3, refill_per_s=100)
    name = fresh()
    bucket.take(name)
    time.sleep(0.2)  # worth 20 tokens at 100/s; the bucket must stop at 3

    assert bucket.take(name).remaining == 2  # 3 (capped) - 1
    stored = int(client.hget(bucket.key(name), "tokens") or 0)
    assert stored <= 3 * MICRO


def test_buckets_are_per_name(client: redis.Redis) -> None:
    bucket = TokenBucket(client, capacity=2, refill_per_s=1)
    a, b = fresh(), fresh()
    drain(client, bucket, a)
    assert bucket.take(b) == Decision(allowed=True, remaining=1, retry_after_us=0)


# ------------------------------------------------------------------ housekeeping


def test_an_idle_bucket_expires(client: redis.Redis) -> None:
    """Expired == full, so the key only needs to live until it would be full."""
    bucket = TokenBucket(client, capacity=20, refill_per_s=10)
    name = fresh()
    bucket.take(name)
    ttl_ms = client.pttl(bucket.key(name))
    assert 0 < ttl_ms <= 2_000 + 1_000  # 20 / 10 per s = 2 s to fill, + 1 s margin


def test_the_script_is_reloaded_after_redis_forgets_it(client: redis.Redis) -> None:
    """EVALSHA fails with NOSCRIPT after a restart or SCRIPT FLUSH; we resend it."""
    bucket = TokenBucket(client, capacity=5, refill_per_s=1)
    name = fresh()
    assert bucket.take(name).remaining == 4
    client.script_flush()
    assert bucket.take(name).remaining == 3


def test_the_timestamp_is_stored_exactly(client: redis.Redis) -> None:
    """Lua's default number formatting keeps 14 digits; a microsecond time has 16."""
    bucket = TokenBucket(client, capacity=5, refill_per_s=1)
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
    bucket = TokenBucket(client, capacity=20, refill_per_s=1)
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


class SilentServer:
    """Accepts TCP connections and never answers: a hung Redis. Counts connections."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self.held: list[socket.socket] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            self.connections += 1
            self.held.append(conn)  # keep it open, say nothing

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)
        for conn in self.held:
            conn.close()
        self.sock.close()


def test_a_hung_redis_fails_fast_and_is_tried_once() -> None:
    server = SilentServer()
    try:
        settings = Settings(
            database_url="unused",
            redis_url=f"redis://127.0.0.1:{server.port}/0",
            redis_timeout_ms=50,
        )
        bucket = TokenBucket(make_redis(settings), capacity=5, refill_per_s=1)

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
    with socket.socket() as s:  # find a port, then free it: nothing listens there
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    settings = Settings(database_url="unused", redis_url=f"redis://127.0.0.1:{port}/0")
    bucket = TokenBucket(make_redis(settings), capacity=5, refill_per_s=1)

    started = time.monotonic()
    with pytest.raises(redis.ConnectionError):
        bucket.take(fresh())
    assert time.monotonic() - started < 1.0
