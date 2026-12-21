"""The rate limit on real requests (Week 3 step 8, ADR 0005).

Most tests use a real Redis (Testcontainers) with a burst of 3 and a refill
of 1 token per second, the slowest the settings allow. Bounds that depend on
refill are measured with Redis ``TIME`` around the calls, as in
``test_ratelimit.py``, so a slow runner can't make them flaky.
"""

import logging
import math
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest
import redis
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from ledger.api.ratelimit import RateLimiter
from ledger.config import Settings
from ledger.main import create_app
from ledger.models import IdempotencyKey, MerchantRateLimit
from ledger.ratelimit import KEY_PREFIX, MICRO, BucketLimit, Decision
from tests.integration.broken_redis import SilentServer, dead_redis_url
from tests.integration.conftest import Merchant, create_merchant, insert_account
from tests.integration.test_auth import protected_routes

BURST = 3
REFILL_PER_S = 1
MAX_CALLS = 1_000  # safety stop for drain loops
LOGGER = "ledger.api.ratelimit"


@contextmanager
def app_client(database_url: str, **settings: object) -> Iterator[TestClient]:
    app = create_app(Settings.model_validate({"database_url": database_url, **settings}))
    with TestClient(app) as c:
        yield c


@pytest.fixture
def client(database_url: str, redis_url: str) -> Iterator[TestClient]:
    """Rate limiting ON, against the test Redis. (Overrides conftest's ``client``.)"""
    with app_client(
        database_url,
        redis_url=redis_url,
        # Generous: a slow runner must not turn these tests into fail-open tests.
        redis_timeout_ms=2_000,
        rate_limit_burst=BURST,
        rate_limit_refill_per_s=REFILL_PER_S,
    ) as c:
        yield c


@pytest.fixture
def redis_client(redis_url: str) -> Iterator[redis.Redis]:
    r = redis.Redis.from_url(redis_url)
    yield r
    r.close()


@pytest.fixture
def merchant(engine: Engine) -> Merchant:
    return create_merchant(engine)


def now_us(r: redis.Redis) -> int:
    seconds, micros = r.time()
    return int(seconds) * MICRO + int(micros)


def refilled_at_most(start_us: int, end_us: int) -> int:
    """Whole tokens that can have come back between two Redis TIME readings."""
    return math.floor(REFILL_PER_S * (end_us - start_us) / MICRO)


def balance(client: TestClient, merchant: Merchant) -> Response:
    return client.get(f"/v1/accounts/{merchant.id}/balance", headers=merchant.headers)


def drain(client: TestClient, merchant: Merchant) -> tuple[int, Response]:
    """Send cheap GETs until one is refused. Returns (how many passed, the 429)."""
    for passed in range(MAX_CALLS):
        resp = balance(client, merchant)
        if resp.status_code == 429:
            return passed, resp
        assert resp.status_code == 200, resp.text
    raise AssertionError("never rate limited")


def authorize(
    client: TestClient, merchant: Merchant, customer: uuid.UUID, key: str, amount: object = 100
) -> Response:
    return client.post(
        "/v1/payments",
        json={"customer_id": str(customer), "amount_paise": amount},
        headers={**merchant.headers, "Idempotency-Key": key},
    )


def assert_429(resp: Response) -> None:
    assert resp.status_code == 429, resp.text
    assert resp.json() == {
        "error": {"code": "rate_limited", "message": "rate limit exceeded, retry later"}
    }
    # At 1 token/s the next token is at most 1 s away, rounded up: always 1.
    assert resp.headers["Retry-After"] == "1"


def stored_keys(engine: Engine, key: str) -> int:
    with engine.connect() as conn:
        n: int = conn.execute(
            select(func.count()).select_from(IdempotencyKey).where(IdempotencyKey.key == key)
        ).scalar_one()
    return n


# ------------------------------------------------------------------ the 429


def test_a_burst_passes_then_429_with_retry_after(
    client: TestClient, redis_client: redis.Redis, merchant: Merchant
) -> None:
    start = now_us(redis_client)
    passed, refused = drain(client, merchant)
    end = now_us(redis_client)

    assert BURST <= passed <= BURST + refilled_at_most(start, end), passed
    assert_429(refused)


def test_writes_replays_and_invalid_bodies_all_take_a_token(
    client: TestClient, redis_client: redis.Redis, engine: Engine, merchant: Merchant
) -> None:
    """D4: every request costs us work, so every request counts."""
    customer = insert_account(engine)
    key = f"key-{uuid.uuid4()}"
    start = now_us(redis_client)

    assert authorize(client, merchant, customer, key).status_code == 201
    replay = authorize(client, merchant, customer, key)
    assert (replay.status_code, replay.headers["Idempotent-Replayed"]) == (201, "true")
    invalid = authorize(client, merchant, customer, f"key-{uuid.uuid4()}", amount=100.0)
    assert invalid.status_code == 422  # validated *after* the token was taken

    # Those three used the whole burst: only refilled tokens can still pass.
    extra, refused = drain(client, merchant)
    end = now_us(redis_client)
    assert extra <= refilled_at_most(start, end), extra
    assert_429(refused)


def test_a_429_does_not_use_up_the_idempotency_key(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    """The limit runs before the handler, so a 429 is never stored. After
    waiting ``Retry-After``, the same key runs for real."""
    customer = insert_account(engine)
    # Draining and the POST are separate requests, and a token could refill
    # in between on a very slow runner. Then that key really was used, so
    # try again with a fresh one.
    for _ in range(5):
        drain(client, merchant)
        key = f"key-{uuid.uuid4()}"
        refused = authorize(client, merchant, customer, key)
        if refused.status_code == 429:
            break
    else:
        raise AssertionError("could not get a 429 on the POST in 5 tries")

    assert_429(refused)
    assert stored_keys(engine, key) == 0

    # Retry-After is rounded *up* from the bucket's own wait, so after
    # sleeping it there is at least one token.
    time.sleep(int(refused.headers["Retry-After"]))
    ok = authorize(client, merchant, customer, key)
    assert ok.status_code == 201, ok.text
    assert ok.headers["Idempotent-Replayed"] == "false"
    assert stored_keys(engine, key) == 1


# ------------------------------------------------------------------ whose bucket


def test_one_merchant_running_out_does_not_affect_another(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    drain(client, merchant)
    other = create_merchant(engine)
    assert balance(client, other).status_code == 200


# ------------------------------------------------------------------ per-merchant overrides (0006)


def set_limit(engine: Engine, merchant: Merchant, burst: int, refill_per_min: int) -> None:
    with Session(engine) as s, s.begin():
        s.merge(
            MerchantRateLimit(merchant_id=merchant.id, burst=burst, refill_per_min=refill_per_min)
        )


def clear_limit(engine: Engine, merchant: Merchant) -> None:
    with engine.begin() as conn:
        conn.execute(delete(MerchantRateLimit).where(MerchantRateLimit.merchant_id == merchant.id))


def test_an_override_replaces_the_default_for_that_merchant_only(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    demo = create_merchant(engine)
    set_limit(engine, demo, burst=2, refill_per_min=6)  # the demo's rate, a smaller burst

    passed, refused = drain(client, demo)
    assert passed == 2  # its own burst, not the default 3
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "rate_limited"
    # 6/min: the next token is up to 10 s away (the default would say 1).
    assert refused.headers["Retry-After"] == "10"

    # The other merchant still has the default burst (3; 1/s refills ~0 here).
    passed, refused = drain(client, merchant)
    assert BURST <= passed <= BURST + 1
    assert refused.headers["Retry-After"] == "1"


def test_a_looser_override_applies_from_the_next_request(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    """Proves the change is read, whatever the runner's speed: under the first
    limit (1 token a minute) nothing comes back for 60 s, so a 200 right after
    loosening can only come from the new limit, not from refill."""
    set_limit(engine, merchant, burst=1, refill_per_min=1)
    passed, refused = drain(client, merchant)
    assert passed == 1
    assert refused.headers["Retry-After"] == "60"  # the strict limit is in force
    # 100,000 tokens/s: refilled within microseconds. Overrides may be looser.
    set_limit(engine, merchant, burst=50, refill_per_min=6_000_000)
    assert balance(client, merchant).status_code == 200


def test_removing_the_override_restores_the_default(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    set_limit(engine, merchant, burst=1, refill_per_min=1)  # 1 token a minute
    _, refused = drain(client, merchant)
    assert refused.headers["Retry-After"] == "60"
    clear_limit(engine, merchant)
    # Default refill (1/s): either a token is already back, or it is at most 1 s away.
    resp = balance(client, merchant)
    assert resp.status_code == 200 or resp.headers["Retry-After"] == "1", resp.headers


def test_health_and_401s_touch_no_bucket(
    client: TestClient, redis_client: redis.Redis, merchant: Merchant
) -> None:
    """/health isn't limited, and the limit needs a merchant, so it runs after auth."""
    pattern = f"{KEY_PREFIX}*"
    before = set(redis_client.scan_iter(pattern))
    for _ in range(5):
        assert client.get("/health").status_code == 200
        assert client.get(f"/v1/payments/{uuid.uuid4()}").status_code == 401
        resp = client.get(
            f"/v1/payments/{uuid.uuid4()}", headers={"Authorization": "Bearer sk_" + "d" * 43}
        )
        assert resp.status_code == 401
    after = set(redis_client.scan_iter(pattern))
    assert after <= before  # nothing new (old buckets may have expired)

    # Control: an authenticated request does create a bucket under this
    # pattern, so the scan above can see one (it can't silently match nothing).
    assert balance(client, merchant).status_code == 200
    assert f"{KEY_PREFIX}{merchant.id}".encode() in set(redis_client.scan_iter(pattern))


# ------------------------------------------------------------------ the guard


class RefusingBucket:
    """A bucket that is always empty: wait 1 s."""

    def take(self, name: str, cost: int = 1, limit: BucketLimit | None = None) -> Decision:
        return Decision(allowed=False, remaining=0, retry_after_us=MICRO)


def test_every_route_except_health_is_rate_limited(database_url: str, engine: Engine) -> None:
    """Walks the app's routes, so an endpoint added without the limit fails here.

    The bucket always refuses, so the test checks the wiring, not refill
    timing. Requests carry no body and no Idempotency-Key: a 429 (not 422)
    also shows the limit runs before validation.
    """
    merchant = create_merchant(engine)
    with app_client(database_url, rate_limit_enabled=False) as c:
        c.app.state.rate_limiter = RateLimiter(RefusingBucket())  # type: ignore[attr-defined]
        routes = protected_routes(c)
        assert len(routes) == 7, routes
        for method, path in routes:
            url = path.replace("{payment_id}", str(uuid.uuid4())).replace(
                "{account_id}", str(uuid.uuid4())
            )
            resp = c.request(method, url, headers=merchant.headers)
            assert resp.status_code == 429, f"{method} {path} answered {resp.status_code}"
            assert_429(resp)
        assert c.get("/health").status_code == 200


# ------------------------------------------------------------------ Redis down: fail open


def fail_open_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


def assert_requests_succeed_quickly(
    send: Callable[[], Response], expected_status: int, times: int = 5
) -> None:
    for _ in range(times):
        started = time.monotonic()
        resp = send()
        elapsed = time.monotonic() - started
        assert resp.status_code == expected_status, resp.text
        # Redis budget 50 ms, no retries. 1 s is generous for any runner and
        # still far from "hung"; the real proof is that the request succeeded.
        assert elapsed < 1.0, elapsed


@pytest.mark.parametrize("broken", ["dead-port", "hung"])
def test_redis_down_fails_open_with_one_warning(
    broken: str, database_url: str, engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    server = SilentServer() if broken == "hung" else None
    url = server.url if server else dead_redis_url()
    merchant = create_merchant(engine)
    customer = insert_account(engine)
    try:
        with (
            caplog.at_level(logging.WARNING, logger=LOGGER),
            app_client(database_url, redis_url=url, redis_timeout_ms=50) as c,
        ):
            assert_requests_succeed_quickly(lambda: balance(c, merchant), 200)
            assert_requests_succeed_quickly(
                lambda: authorize(c, merchant, customer, f"key-{uuid.uuid4()}"), 201
            )
    finally:
        if server:
            server.close()

    # 10 requests failed open; the throttle let one warning through.
    error = "TimeoutError" if server else "ConnectionError"
    assert fail_open_warnings(caplog) == [f"Redis unavailable, rate limit not applied ({error})"]


def test_disabled_means_no_redis_calls_and_no_warnings(
    database_url: str, engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    server = SilentServer()
    merchant = create_merchant(engine)
    try:
        with (
            caplog.at_level(logging.WARNING, logger=LOGGER),
            app_client(database_url, redis_url=server.url, rate_limit_enabled=False) as c,
        ):
            for _ in range(BURST + 5):
                assert balance(c, merchant).status_code == 200
        time.sleep(0.2)  # let the accept loop record any late connection
        assert server.connections == 0
    finally:
        server.close()
    assert fail_open_warnings(caplog) == []
