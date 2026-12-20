"""Metrics pieces that need no app or DB (Week 4 step 1, ADR 0006)."""

import pytest
import redis
from prometheus_client import CollectorRegistry, Counter
from pydantic import ValidationError

from ledger.api.ratelimit import RateLimiter
from ledger.config import Settings
from ledger.metrics import UNMATCHED_ROUTE, route_template
from tests.unit.test_rate_limit_warning import StubBucket

DB = "postgresql+psycopg://u:p@localhost/db"


def test_route_template_uses_the_matched_route() -> None:
    class Route:
        path = "/v1/payments/{payment_id}"

    assert route_template({"type": "http", "route": Route()}) == "/v1/payments/{payment_id}"


def test_route_template_without_a_match() -> None:
    assert route_template({"type": "http"}) == UNMATCHED_ROUTE


def test_metrics_token_unset_or_empty_means_open() -> None:
    assert Settings(database_url=DB).metrics_token is None
    assert Settings.model_validate({"database_url": DB, "metrics_token": ""}).metrics_token is None


def test_metrics_token_must_not_be_short() -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"database_url": DB, "metrics_token": "short"})


def test_metrics_token_is_hidden_in_repr() -> None:
    settings = Settings.model_validate({"database_url": DB, "metrics_token": "s" * 32})
    assert "s" * 32 not in repr(settings)


def test_every_fail_open_is_counted_even_when_the_log_is_throttled() -> None:
    registry = CollectorRegistry()
    counter = Counter("fail_open", "test", registry=registry)
    limiter = RateLimiter(
        StubBucket(redis.ConnectionError("down")),  # type: ignore[arg-type]
        fail_open_counter=counter,
    )
    for _ in range(5):
        limiter.check("merchant")  # allowed: no exception
    assert registry.get_sample_value("fail_open_total") == 5
