"""The database itself must refuse unbalanced or edited ledger data."""

import uuid

import pytest
from sqlalchemy import Engine, insert, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from ledger.models import LedgerEntry
from ledger.services.balance import get_account_balance
from tests.integration.conftest import insert_account, insert_payment, post_entries

CHECK_VIOLATION = "23514"
RESTRICT_VIOLATION = "23001"


def balance(engine: Engine, account_id: uuid.UUID) -> int:
    """Via the balance service (the API only shows merchants their own balance)."""
    with Session(engine) as session, session.begin():
        found = get_account_balance(session, account_id)
    assert found is not None
    return found.balance_paise


def sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


def test_unbalanced_entries_fail_at_commit(engine: Engine) -> None:
    acct = insert_account(engine)
    payment_id = insert_payment(engine, insert_account(engine, "merchant"), acct)

    with engine.connect() as conn:
        # The INSERT itself succeeds: the check is deferred...
        conn.execute(
            insert(LedgerEntry),
            {"payment_id": payment_id, "account_id": acct, "amount_paise": -500, "kind": "capture"},
        )
        # ...until COMMIT, which must fail.
        with pytest.raises(IntegrityError) as exc_info:
            conn.commit()
    assert sqlstate(exc_info.value) == CHECK_VIOLATION

    # Nothing was persisted.
    assert balance(engine, acct) == 0


def test_balanced_legs_inserted_separately_commit(engine: Engine) -> None:
    a, b = insert_account(engine), insert_account(engine, "merchant")
    payment_id = insert_payment(engine, b, a)

    with engine.begin() as conn:  # one transaction, two statements
        conn.execute(
            insert(LedgerEntry),
            {"payment_id": payment_id, "account_id": a, "amount_paise": -700, "kind": "capture"},
        )
        conn.execute(
            insert(LedgerEntry),
            {"payment_id": payment_id, "account_id": b, "amount_paise": 700, "kind": "capture"},
        )

    assert balance(engine, b) == 700


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE ledger_entries SET amount_paise = 1 WHERE payment_id = :pid",
        "DELETE FROM ledger_entries WHERE payment_id = :pid",
        "TRUNCATE ledger_entries",
    ],
)
def test_ledger_is_append_only(engine: Engine, statement: str) -> None:
    a, b = insert_account(engine), insert_account(engine, "merchant")
    payment_id = insert_payment(engine, b, a)
    post_entries(engine, payment_id, [(a, -100), (b, 100)])

    with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
        conn.execute(text(statement), {"pid": payment_id})
    assert sqlstate(exc_info.value) == RESTRICT_VIOLATION

    assert balance(engine, b) == 100
