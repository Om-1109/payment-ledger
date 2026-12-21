"""Rate-limit settings and Decision helpers (pure; no Redis)."""

import pytest
from pydantic import ValidationError

from ledger.config import Settings
from ledger.models.merchant_rate_limit import MAX_BURST, MAX_REFILL_PER_MIN
from ledger.ratelimit import UNITS_PER_TOKEN, BucketLimit, Decision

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


@pytest.mark.parametrize(
    ("burst", "refill_per_min"),
    [(0, 1), (1, 0), (-1, 1), (MAX_BURST + 1, 1), (1, MAX_REFILL_PER_MIN + 1)],
    ids=["no-burst", "no-refill", "negative", "burst-too-big", "refill-too-fast"],
)
def test_bucket_limit_rejects_out_of_range_values(burst: int, refill_per_min: int) -> None:
    """Same bounds as the DB's CHECKs: the Lua arithmetic is exact only within them."""
    with pytest.raises(ValueError):
        BucketLimit(burst, refill_per_min)


def test_bucket_limit_accepts_the_bounds() -> None:
    assert BucketLimit(1, 1) != BucketLimit(MAX_BURST, MAX_REFILL_PER_MIN)


def test_global_settings_are_per_second() -> None:
    assert BucketLimit.per_second(20, 10) == BucketLimit(20, 600)  # D4 defaults
    # The settings' own upper bounds still make a valid limit.
    assert BucketLimit.per_second(100_000, 100_000) == BucketLimit(MAX_BURST, MAX_REFILL_PER_MIN)


def test_the_largest_bucket_stays_exact_in_lua() -> None:
    """Lua numbers are doubles: exact for integers up to 2**53. The largest
    value the script computes is one full bucket plus one rate's worth."""
    assert MAX_BURST * UNITS_PER_TOKEN + MAX_REFILL_PER_MIN < 2**53
