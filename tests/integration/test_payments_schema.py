"""Migration 0003: the database itself refuses impossible payments and orphan entries."""

import time
import uuid
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, insert, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from ledger.models import LedgerEntry, Payment
from ledger.services.state_machine import PaymentStatus
from tests.integration.conftest import REPO_ROOT, create_account, insert_payment, post_entries

CHECK_VIOLATION = "23514"
FK_VIOLATION = "23503"


def diag(exc: DBAPIError) -> tuple[str | None, str | None]:
    sqlstate = getattr(exc.orig, "sqlstate", None)
    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    return sqlstate, constraint


@pytest.fixture
def accounts(client: TestClient) -> tuple[uuid.UUID, uuid.UUID]:
    return create_account(client, "merchant"), create_account(client, "customer")


def test_valid_payment_gets_defaults(engine: Engine, accounts: tuple[uuid.UUID, uuid.UUID]) -> None:
    merchant, customer = accounts
    pid = insert_payment(engine, merchant, customer, 50_000, PaymentStatus.AUTHORIZED)

    with engine.connect() as conn:
        row = conn.execute(select(Payment).where(Payment.id == pid)).one()
    assert row.refunded_paise == 0
    assert row.status == "authorized"
    assert row.created_at is not None
    assert row.updated_at == row.created_at  # same transaction, same now()


# Each case breaks exactly one rule. "expected" is the set of constraints that
# may report it (some rows break two rules; Postgres reports only one).
BAD_PAYMENTS: list[tuple[str, dict[str, Any], set[str]]] = [
    ("zero amount", {"amount_paise": 0}, {"ck_payments_amount_positive"}),
    ("negative amount", {"amount_paise": -1}, {"ck_payments_amount_positive"}),
    ("unknown status", {"status": "pending"}, {"ck_payments_status"}),
    (
        "refund more than amount",
        {"status": "refunded", "refunded_paise": 10_001},
        {"ck_payments_refunded_lte_amount", "ck_payments_status_matches_refunded"},
    ),
    (
        "negative refund",
        {"status": "partially_refunded", "refunded_paise": -1},
        {"ck_payments_refunded_nonnegative", "ck_payments_status_matches_refunded"},
    ),
    (
        "refunded but nothing refunded",
        {"status": "refunded", "refunded_paise": 0},
        {"ck_payments_status_matches_refunded"},
    ),
    (
        "partially refunded but fully refunded",
        {"status": "partially_refunded", "refunded_paise": 10_000},
        {"ck_payments_status_matches_refunded"},
    ),
    (
        "captured with a refund",
        {"status": "captured", "refunded_paise": 1},
        {"ck_payments_status_matches_refunded"},
    ),
    (
        "voided with a refund",
        {"status": "voided", "refunded_paise": 1},
        {"ck_payments_status_matches_refunded"},
    ),
]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [(o, e) for _, o, e in BAD_PAYMENTS],
    ids=[name for name, _, _ in BAD_PAYMENTS],
)
def test_impossible_payments_are_rejected(
    engine: Engine,
    accounts: tuple[uuid.UUID, uuid.UUID],
    overrides: dict[str, Any],
    expected: set[str],
) -> None:
    merchant, customer = accounts
    values: dict[str, Any] = {
        "merchant_id": merchant,
        "customer_id": customer,
        "amount_paise": 10_000,
        "status": "captured",
        "refunded_paise": 0,
    } | overrides

    with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
        conn.execute(insert(Payment).values(**values))
    sqlstate, constraint = diag(exc_info.value)
    assert sqlstate == CHECK_VIOLATION
    assert constraint in expected


def test_merchant_cannot_pay_itself(engine: Engine, client: TestClient) -> None:
    acct = create_account(client, "merchant")
    with pytest.raises(IntegrityError) as exc_info:
        insert_payment(engine, acct, acct)
    assert diag(exc_info.value) == (CHECK_VIOLATION, "ck_payments_merchant_ne_customer")


@pytest.mark.parametrize("side", ["merchant", "customer"])
def test_payment_needs_existing_accounts(
    engine: Engine, accounts: tuple[uuid.UUID, uuid.UUID], side: str
) -> None:
    merchant, customer = accounts
    if side == "merchant":
        merchant = uuid.uuid4()
    else:
        customer = uuid.uuid4()
    with pytest.raises(IntegrityError) as exc_info:
        insert_payment(engine, merchant, customer)
    assert diag(exc_info.value) == (FK_VIOLATION, f"fk_payments_{side}_id_accounts")


def test_ledger_entry_needs_existing_payment(
    engine: Engine, accounts: tuple[uuid.UUID, uuid.UUID]
) -> None:
    merchant, customer = accounts
    with pytest.raises(IntegrityError) as exc_info:
        post_entries(engine, uuid.uuid4(), [(customer, -100), (merchant, 100)])
    assert diag(exc_info.value) == (FK_VIOLATION, "fk_ledger_entries_payment_id_payments")


def test_ledger_entry_kind_is_checked(
    engine: Engine, accounts: tuple[uuid.UUID, uuid.UUID]
) -> None:
    merchant, customer = accounts
    pid = insert_payment(engine, merchant, customer)
    with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
        conn.execute(
            insert(LedgerEntry),
            [
                {"payment_id": pid, "account_id": customer, "amount_paise": -1, "kind": "fee"},
                {"payment_id": pid, "account_id": merchant, "amount_paise": 1, "kind": "fee"},
            ],
        )
    assert diag(exc_info.value) == (CHECK_VIOLATION, "ck_ledger_entries_kind")


def test_payment_with_entries_cannot_be_deleted(
    engine: Engine, accounts: tuple[uuid.UUID, uuid.UUID]
) -> None:
    merchant, customer = accounts
    pid = insert_payment(engine, merchant, customer, 10_000)
    post_entries(engine, pid, [(customer, -10_000), (merchant, 10_000)])

    with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
        conn.execute(text("DELETE FROM payments WHERE id = :id"), {"id": pid})
    assert diag(exc_info.value) == (FK_VIOLATION, "fk_ledger_entries_payment_id_payments")


def test_updated_at_moves_on_update(engine: Engine, accounts: tuple[uuid.UUID, uuid.UUID]) -> None:
    merchant, customer = accounts
    pid = insert_payment(engine, merchant, customer, status=PaymentStatus.AUTHORIZED)
    time.sleep(0.01)  # now() is per transaction; make sure the clock has moved

    with Session(engine) as session, session.begin():
        payment = session.get_one(Payment, pid)
        payment.status = PaymentStatus.CAPTURED

    with Session(engine) as session:
        payment = session.get_one(Payment, pid)
        assert payment.updated_at > payment.created_at


def test_models_match_migrations(database_url: str) -> None:
    """`alembic check`: fails if a model and the migrated schema have drifted apart."""
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.check(cfg)
