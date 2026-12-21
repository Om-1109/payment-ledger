"""services/rate_limits.py against real Postgres: concurrent sets don't collide."""

import threading
import time

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from ledger.models import MerchantRateLimit
from ledger.ratelimit import BucketLimit
from ledger.services import rate_limits as svc
from tests.integration.conftest import insert_account


def test_two_concurrent_sets_for_a_new_merchant_last_commit_wins(engine: Engine) -> None:
    """A inserts and holds its transaction open; B's insert must wait on the
    primary key. When A commits, B must turn into an update, not fail with a
    unique violation (which a plain INSERT would)."""
    merchant = insert_account(engine, "merchant")
    a_inserted = threading.Event()
    b_error: list[BaseException] = []

    def operator_b() -> None:
        a_inserted.wait(10)
        try:
            with Session(engine) as s, s.begin():
                svc.set_rate_limit(s, merchant, BucketLimit(500, 60_000))
        except BaseException as exc:  # reported to the main thread
            b_error.append(exc)

    b = threading.Thread(target=operator_b)
    b.start()
    with Session(engine) as s, s.begin():
        svc.set_rate_limit(s, merchant, BucketLimit(10, 6))
        a_inserted.set()
        time.sleep(0.3)  # B is now blocked on our uncommitted row
        assert b.is_alive(), "B didn't wait for A's row"
    b.join(10)

    assert not b.is_alive()
    assert b_error == []
    with Session(engine) as s:
        row = s.scalars(
            select(MerchantRateLimit).where(MerchantRateLimit.merchant_id == merchant)
        ).one()
    assert (row.burst, row.refill_per_min) == (500, 60_000)  # B committed last


def test_set_returns_the_stored_row(engine: Engine) -> None:
    merchant = insert_account(engine, "merchant")
    with Session(engine, expire_on_commit=False) as s, s.begin():
        first = svc.set_rate_limit(s, merchant, BucketLimit(10, 6))
        again = svc.set_rate_limit(s, merchant, BucketLimit(20, 12))
    assert (again.burst, again.refill_per_min) == (20, 12)
    assert again is first  # same identity, refreshed in place (populate_existing)


def test_clear_unknown_override_returns_false(engine: Engine) -> None:
    merchant = insert_account(engine, "merchant")
    with Session(engine) as s, s.begin():
        assert svc.clear_rate_limit(s, merchant) is False
