"""Rate-limit settings and Decision helpers (pure; no Redis)."""

import pytest
import redis
from pydantic import ValidationError

from ledger.config import Settings
from ledger.ratelimit import Decision, TokenBucket

ENV_VARS = (
    "REDIS_URL",
    "REDIS_TIMEOUT_MS",
    "RATE_LIMIT_ENABLED",
    "RATE_LIMIT_BURST",
    "RATE_LIMIT_REFILL_PER_S",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.mark.usefixtures("clean_env")
def test_defaults_match_the_week3_decisions() -> None:
    s = Settings(_env_file=None, database_url="x")
    assert (s.rate_limit_burst, s.rate_limit_refill_per_s) == (20, 10)  # D4
    assert s.redis_timeout_ms == 50  # D3
    assert s.redis_url == "redis://localhost:6379/0"
    assert s.rate_limit_enabled is True  # on unless explicitly turned off


@pytest.mark.usefixtures("clean_env")
@pytest.mark.parametrize(
    "field", ["rate_limit_burst", "rate_limit_refill_per_s", "redis_timeout_ms"]
)
def test_zero_is_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"database_url": "x", field: 0})


@pytest.mark.parametrize(
    ("decision", "seconds"),
    [
        (Decision(True, 5, 0), 0),
        (Decision(False, 0, 1), 1),  # 1 microsecond still means "after 1 s"
        (Decision(False, 0, 1_000_000), 1),
        (Decision(False, 0, 1_000_001), 2),  # always rounded up, never early
    ],
)
def test_retry_after_s_rounds_up(decision: Decision, seconds: int) -> None:
    assert decision.retry_after_s == seconds


@pytest.mark.parametrize(("capacity", "rate"), [(0, 1), (1, 0)])
def test_bucket_rejects_empty_configs(capacity: int, rate: int) -> None:
    with pytest.raises(ValueError):
        TokenBucket(redis.Redis(), capacity=capacity, refill_per_s=rate)  # never connects
