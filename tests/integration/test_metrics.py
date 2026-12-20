"""GET /metrics and what the middleware counts (Week 4 step 1, ADR 0006).

Most checks read the app's own registry with ``get_sample_value`` (exact
numbers). One test parses the scraped text, which is what Prometheus sees.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import Engine

from ledger.config import Settings
from ledger.main import create_app
from ledger.metrics import UNMATCHED_ROUTE, Metrics
from tests.integration.broken_redis import dead_redis_url
from tests.integration.conftest import create_customer, create_merchant
from tests.integration.payments_client import PaymentsClient

PAYMENT_ROUTE = "/v1/payments/{payment_id}"
TOKEN = "t" * 32


@contextmanager
def app_client(
    database_url: str, raise_server_exceptions: bool = True, **settings: object
) -> Iterator[TestClient]:
    values = {"database_url": database_url, "rate_limit_enabled": False, **settings}
    app = create_app(Settings.model_validate(values))
    with TestClient(app, raise_server_exceptions=raise_server_exceptions) as c:
        yield c


def metrics_of(c: TestClient) -> Metrics:
    app: FastAPI = c.app  # type: ignore[assignment]
    m: Metrics = app.state.metrics
    return m


def sample(c: TestClient, name: str, **labels: str) -> float:
    """A sample's value, 0 if that label set hasn't been seen yet."""
    return metrics_of(c).registry.get_sample_value(name, labels) or 0.0


def requests(c: TestClient, method: str, route: str, status: int) -> float:
    return sample(c, "http_requests_total", method=method, route=route, status=str(status))


def errors(c: TestClient, status: int, code: str) -> float:
    return sample(c, "ledger_error_responses_total", status=str(status), code=code)


# ------------------------------------------------------------------ the endpoint


def test_metrics_is_open_without_a_key_and_is_not_counted(client: TestClient) -> None:
    client.get("/health")
    resp = client.get("/metrics")  # no Authorization header at all
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    families = {f.name for f in text_string_to_metric_families(resp.text)}
    assert {
        "http_requests",
        "http_request_duration_seconds",
        "ledger_error_responses",
        "ledger_rate_limit_fail_open",
        "ledger_db_pool_checked_out",
    } <= families
    client.get("/metrics")
    assert requests(client, "GET", "/metrics", 200) == 0  # scrapes don't count
    assert requests(client, "GET", "/health", 200) == 1


def test_metrics_is_not_rate_limited(database_url: str, redis_url: str) -> None:
    # A real limiter with a burst of 1: /metrics has no merchant and must
    # never touch a bucket, however often it is scraped.
    with app_client(
        database_url,
        rate_limit_enabled=True,
        redis_url=redis_url,
        redis_timeout_ms=2_000,
        rate_limit_burst=1,
        rate_limit_refill_per_s=1,
    ) as c:
        assert all(c.get("/metrics").status_code == 200 for _ in range(5))


def test_metrics_token_when_set(database_url: str) -> None:
    with app_client(database_url, metrics_token=TOKEN) as c:
        missing = c.get("/metrics")
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "unauthenticated"
        wrong = c.get("/metrics", headers={"Authorization": "Bearer " + "x" * 32})
        assert wrong.status_code == 401
        assert wrong.headers["WWW-Authenticate"] == 'Bearer error="invalid_token"'
        ok = c.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200


def test_merchant_api_key_does_not_open_protected_metrics(
    database_url: str, engine: Engine
) -> None:
    merchant = create_merchant(engine)
    with app_client(database_url, metrics_token=TOKEN) as c:
        assert c.get("/metrics", headers=merchant.headers).status_code == 401


# ------------------------------------------------------------------ labels


def test_routes_are_labelled_by_template_never_by_id(client: TestClient, engine: Engine) -> None:
    merchant = create_merchant(engine)
    missing_id = uuid.uuid4()
    resp = client.get(f"/v1/payments/{missing_id}", headers=merchant.headers)
    assert resp.status_code == 404

    assert requests(client, "GET", PAYMENT_ROUTE, 404) == 1
    assert errors(client, 404, "not_found") == 1
    assert (
        sample(
            client,
            "http_request_duration_seconds_count",
            method="GET",
            route=PAYMENT_ROUTE,
            status="404",
        )
        == 1
    )
    assert str(missing_id) not in client.get("/metrics").text


def test_unknown_paths_share_one_label(client: TestClient) -> None:
    ids = [uuid.uuid4() for _ in range(3)]
    for i in ids:
        assert client.get(f"/scanner/{i}").status_code == 404
    assert requests(client, "GET", UNMATCHED_ROUTE, 404) == 3
    text = client.get("/metrics").text
    assert not any(str(i) in text for i in ids)


# ------------------------------------------------------------------ error codes


def test_401_is_counted_by_code(client: TestClient) -> None:
    assert client.get(f"/v1/payments/{uuid.uuid4()}").status_code == 401
    assert errors(client, 401, "unauthenticated") == 1


def test_409_is_counted_by_code_including_replays(client: TestClient, engine: Engine) -> None:
    """A stored error replayed from the idempotency key skips the error
    handlers; it must still be counted with its code."""
    merchant = create_merchant(engine)
    api = PaymentsClient(client, merchant)
    customer = create_customer(client, merchant)
    payment_id = uuid.UUID(api.authorize(customer, 1_000).json()["id"])
    assert api.void(payment_id).status_code == 200

    key = f"metrics-{uuid.uuid4()}"
    first = api.capture(payment_id, key=key)  # capture after void: 409
    replay = api.capture(payment_id, key=key)
    assert first.status_code == replay.status_code == 409
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert errors(client, 409, "invalid_transition") == 2


def test_422_is_counted(client: TestClient, engine: Engine) -> None:
    merchant = create_merchant(engine)
    # Missing Idempotency-Key header: a validation error.
    resp = client.post("/v1/payments", json={}, headers=merchant.headers)
    assert resp.status_code == 422
    assert errors(client, 422, "validation_error") == 1


def test_429_is_counted(database_url: str, redis_url: str, engine: Engine) -> None:
    merchant = create_merchant(engine)
    with app_client(
        database_url,
        rate_limit_enabled=True,
        redis_url=redis_url,
        redis_timeout_ms=2_000,
        rate_limit_burst=1,
        rate_limit_refill_per_s=1,
    ) as c:
        url = f"/v1/payments/{uuid.uuid4()}"
        statuses = [c.get(url, headers=merchant.headers).status_code for _ in range(3)]
        assert statuses.count(429) >= 1, statuses  # burst of 1: the rest are limited
        assert errors(c, 429, "rate_limited") == statuses.count(429)
        assert requests(c, "GET", PAYMENT_ROUTE, 429) == statuses.count(429)


def test_unhandled_exception_is_counted_as_500(database_url: str) -> None:
    with app_client(database_url, raise_server_exceptions=False) as c:
        app: FastAPI = c.app  # type: ignore[assignment]

        @app.get("/_test/boom")
        def boom() -> None:
            raise RuntimeError("bug")

        resp = c.get("/_test/boom")
        assert resp.status_code == 500
        assert resp.json()["error"]["code"] == "internal_error"
        assert requests(c, "GET", "/_test/boom", 500) == 1
        assert errors(c, 500, "internal_error") == 1


# ------------------------------------------------------------------ fail open


def test_fail_open_is_counted_and_the_request_succeeds(database_url: str, engine: Engine) -> None:
    """Through create_app's real wiring: Redis refuses connections."""
    merchant = create_merchant(engine)
    with app_client(database_url, rate_limit_enabled=True, redis_url=dead_redis_url()) as c:
        for _ in range(3):
            resp = c.post("/v1/accounts", json={}, headers=merchant.headers)
            assert resp.status_code == 201
        assert sample(c, "ledger_rate_limit_fail_open_total") == 3


# ------------------------------------------------------------------ DB pool


def test_pool_gauges(database_url: str) -> None:
    with app_client(database_url, db_pool_size=3, db_max_overflow=2) as c:
        assert c.get("/health").status_code == 200  # opens one connection
        assert sample(c, "ledger_db_pool_max") == 5
        assert sample(c, "ledger_db_pool_checked_out") == 0
        assert sample(c, "ledger_db_pool_idle") == 1

        app: FastAPI = c.app  # type: ignore[assignment]
        with app.state.session_factory() as session:
            session.connection()  # check a connection out and hold it
            assert sample(c, "ledger_db_pool_checked_out") == 1
            assert sample(c, "ledger_db_pool_idle") == 0
        assert sample(c, "ledger_db_pool_checked_out") == 0
