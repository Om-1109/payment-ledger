"""Migration 0006: merchant_rate_limits rules, enforced by Postgres.

Raw INSERT/UPDATE/DELETE on purpose, around any service, to prove that the
database itself refuses bad rows. Unlike the ledger and api_keys, this is a
config table: updating and deleting a row are allowed.
"""

import time
import uuid
from typing import Any

import pytest
from sqlalchemy import Engine, delete, insert, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ledger.models import MerchantRateLimit
from ledger.models.merchant_rate_limit import MAX_BURST, MAX_REFILL_PER_MIN
from tests.integration.conftest import insert_account

CHECK_VIOLATION = "23514"
FK_VIOLATION = "23503"
UNIQUE_VIOLATION = "23505"


@pytest.fixture
def merchant(engine: Engine) -> uuid.UUID:
    return insert_account(engine, "merchant")


def add_limit(engine: Engine, merchant: uuid.UUID, **override: Any) -> None:
    values: dict[str, Any] = {
        "merchant_id": merchant,
        "burst": 10,
        "refill_per_min": 6,
        **override,
    }
    with engine.begin() as conn:
        conn.execute(insert(MerchantRateLimit).values(**values))


def rejected(engine: Engine, merchant: uuid.UUID, **override: Any) -> tuple[str | None, str | None]:
    with pytest.raises(DBAPIError) as exc_info:
        add_limit(engine, merchant, **override)
    orig = exc_info.value.orig
    return getattr(orig, "sqlstate", None), getattr(
        getattr(orig, "diag", None), "constraint_name", None
    )


def stored(engine: Engine, merchant: uuid.UUID) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            select(MerchantRateLimit.__table__).where(MerchantRateLimit.merchant_id == merchant)
        ).one_or_none()


def test_the_demo_limit_is_stored(engine: Engine, merchant: uuid.UUID) -> None:
    add_limit(engine, merchant, burst=10, refill_per_min=6)
    row = stored(engine, merchant)
    assert (row.burst, row.refill_per_min) == (10, 6)
    assert row.updated_at is not None


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("burst", 1),
        ("burst", MAX_BURST),
        ("refill_per_min", 1),
        ("refill_per_min", MAX_REFILL_PER_MIN),
    ],
)
def test_bounds_are_inclusive(engine: Engine, merchant: uuid.UUID, column: str, value: int) -> None:
    add_limit(engine, merchant, **{column: value})
    assert getattr(stored(engine, merchant), column) == value


@pytest.mark.parametrize(
    ("column", "value", "constraint"),
    [
        ("burst", 0, "ck_merchant_rate_limits_burst_range"),
        ("burst", -1, "ck_merchant_rate_limits_burst_range"),
        ("burst", MAX_BURST + 1, "ck_merchant_rate_limits_burst_range"),
        ("refill_per_min", 0, "ck_merchant_rate_limits_refill_per_min_range"),
        ("refill_per_min", MAX_REFILL_PER_MIN + 1, "ck_merchant_rate_limits_refill_per_min_range"),
    ],
)
def test_out_of_range_values_are_refused(
    engine: Engine, merchant: uuid.UUID, column: str, value: int, constraint: str
) -> None:
    assert rejected(engine, merchant, **{column: value}) == (CHECK_VIOLATION, constraint)


def test_at_most_one_row_per_merchant(engine: Engine, merchant: uuid.UUID) -> None:
    add_limit(engine, merchant)
    assert rejected(engine, merchant, burst=20) == (UNIQUE_VIOLATION, "pk_merchant_rate_limits")


def test_merchant_must_exist(engine: Engine) -> None:
    assert rejected(engine, uuid.uuid4()) == (
        FK_VIOLATION,
        "fk_merchant_rate_limits_merchant_id_accounts",
    )


def test_a_limit_can_be_changed_and_updated_at_moves(engine: Engine, merchant: uuid.UUID) -> None:
    add_limit(engine, merchant, burst=10, refill_per_min=6)
    before = stored(engine, merchant).updated_at
    time.sleep(0.01)  # now() is per transaction; make sure the clock has moved
    with Session(engine) as session, session.begin():
        session.get_one(MerchantRateLimit, merchant).refill_per_min = 60
    row = stored(engine, merchant)
    assert row.refill_per_min == 60
    assert row.updated_at > before


def test_deleting_the_row_goes_back_to_the_default(engine: Engine, merchant: uuid.UUID) -> None:
    add_limit(engine, merchant)
    with engine.begin() as conn:
        conn.execute(delete(MerchantRateLimit).where(MerchantRateLimit.merchant_id == merchant))
    assert stored(engine, merchant) is None
