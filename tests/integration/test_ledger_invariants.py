"""The database itself must refuse unbalanced or edited ledger data."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, insert, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ledger.models import LedgerEntry
from tests.integration.conftest import create_account, insert_payment, post_entries

CHECK_VIOLATION = "23514"
RESTRICT_VIOLATION = "23001"


def sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


def test_unbalanced_entries_fail_at_commit(client: TestClient, engine: Engine) -> None:
    acct = create_account(client)
    payment_id = insert_payment(engine, create_account(client, "merchant"), acct)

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
    assert client.get(f"/v1/accounts/{acct}/balance").json()["balance_paise"] == 0


def test_balanced_legs_inserted_separately_commit(client: TestClient, engine: Engine) -> None:
    a, b = create_account(client), create_account(client, "merchant")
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

    assert client.get(f"/v1/accounts/{b}/balance").json()["balance_paise"] == 700


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE ledger_entries SET amount_paise = 1 WHERE payment_id = :pid",
        "DELETE FROM ledger_entries WHERE payment_id = :pid",
        "TRUNCATE ledger_entries",
    ],
)
def test_ledger_is_append_only(client: TestClient, engine: Engine, statement: str) -> None:
    a, b = create_account(client), create_account(client, "merchant")
    payment_id = insert_payment(engine, b, a)
    post_entries(engine, payment_id, [(a, -100), (b, 100)])

    with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
        conn.execute(text(statement), {"pid": payment_id})
    assert sqlstate(exc_info.value) == RESTRICT_VIOLATION

    assert client.get(f"/v1/accounts/{b}/balance").json()["balance_paise"] == 100
