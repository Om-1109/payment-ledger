"""services/payments.py against real Postgres (no HTTP yet; that's step 7).

Each operation runs inside ``with session.begin():`` exactly like a request
will, so the deferred sum-to-zero trigger really runs at every COMMIT.
"""

import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from ledger.db.session import make_session_factory
from ledger.models import AuditLog, EntryKind, LedgerEntry, Payment
from ledger.services import payments as svc
from ledger.services.balance import to_paise
from ledger.services.errors import DomainError, NotFound
from ledger.services.state_machine import InvalidTransition, PaymentStatus
from tests.integration.conftest import insert_account
from tests.integration.row_lock import HOLD_AT_MOST_S, row_locked

S = PaymentStatus
AMOUNT = 50_000  # Rs 500.00
LOCK_MS = 2_000  # the payment_lock_timeout_ms default


@dataclass(frozen=True)
class Parties:
    merchant: uuid.UUID
    customer: uuid.UUID

    @property
    def actor(self) -> str:
        return f"merchant:{self.merchant}"


@pytest.fixture(scope="module")
def factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def session(factory: sessionmaker[Session]) -> Iterator[Session]:
    with factory() as s:
        yield s


@pytest.fixture
def parties(engine: Engine) -> Parties:
    return Parties(insert_account(engine, "merchant"), insert_account(engine, "customer"))


# ------------------------------------------------------------- helpers


def authorize(session: Session, p: Parties, amount: int = AMOUNT) -> uuid.UUID:
    with session.begin():
        payment = svc.authorize(
            session,
            merchant_id=p.merchant,
            customer_id=p.customer,
            amount_paise=amount,
            actor=p.actor,
        )
    return payment.id


def capture(session: Session, p: Parties, pid: uuid.UUID) -> Payment:
    with session.begin():
        return svc.capture(
            session, payment_id=pid, merchant_id=p.merchant, actor=p.actor, lock_timeout_ms=LOCK_MS
        )


def void(session: Session, p: Parties, pid: uuid.UUID) -> Payment:
    with session.begin():
        return svc.void(
            session, payment_id=pid, merchant_id=p.merchant, actor=p.actor, lock_timeout_ms=LOCK_MS
        )


def refund(session: Session, p: Parties, pid: uuid.UUID, amount: int | None) -> Payment:
    with session.begin():
        return svc.refund(
            session,
            payment_id=pid,
            merchant_id=p.merchant,
            amount_paise=amount,
            actor=p.actor,
            lock_timeout_ms=LOCK_MS,
        )


def entries(engine: Engine, pid: uuid.UUID) -> list[tuple[uuid.UUID, int, str]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(LedgerEntry.account_id, LedgerEntry.amount_paise, LedgerEntry.kind)
            .where(LedgerEntry.payment_id == pid)
            .order_by(LedgerEntry.created_at, LedgerEntry.amount_paise)
        ).all()
    return [(r[0], r[1], r[2]) for r in rows]


def audit(engine: Engine, pid: uuid.UUID) -> list[tuple[str | None, str, str]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(AuditLog.from_status, AuditLog.to_status, AuditLog.actor)
            .where(AuditLog.payment_id == pid)
            .order_by(AuditLog.at, AuditLog.id)
        ).all()
    return [(r[0], r[1], r[2]) for r in rows]


def balance(engine: Engine, account: uuid.UUID) -> int:
    with engine.connect() as conn:
        total = conn.scalar(
            select(func.sum(LedgerEntry.amount_paise)).where(LedgerEntry.account_id == account)
        )
    return to_paise(total)  # SUM(bigint) is NUMERIC -> Decimal; convert exactly


def stored(engine: Engine, pid: uuid.UUID) -> tuple[str, int]:
    with engine.connect() as conn:
        row = conn.execute(
            select(Payment.status, Payment.refunded_paise).where(Payment.id == pid)
        ).one()
    return row[0], row[1]


# ------------------------------------------------------------- happy paths


def test_authorize_posts_nothing_and_audits(
    session: Session, engine: Engine, parties: Parties
) -> None:
    pid = authorize(session, parties)

    assert stored(engine, pid) == (S.AUTHORIZED, 0)
    assert entries(engine, pid) == []  # an authorization moves no money
    assert audit(engine, pid) == [(None, "authorized", parties.actor)]


def test_capture_moves_money_customer_to_merchant(
    session: Session, engine: Engine, parties: Parties
) -> None:
    pid = authorize(session, parties)
    payment = capture(session, parties, pid)

    assert payment.status is S.CAPTURED
    assert payment.updated_at > payment.created_at  # read back via RETURNING
    assert entries(engine, pid) == [
        (parties.customer, -AMOUNT, EntryKind.CAPTURE),
        (parties.merchant, AMOUNT, EntryKind.CAPTURE),
    ]
    assert (balance(engine, parties.customer), balance(engine, parties.merchant)) == (
        -AMOUNT,
        AMOUNT,
    )
    assert audit(engine, pid)[-1] == ("authorized", "captured", parties.actor)


def test_void_posts_nothing(session: Session, engine: Engine, parties: Parties) -> None:
    pid = authorize(session, parties)
    assert void(session, parties, pid).status is S.VOIDED

    assert entries(engine, pid) == []
    assert [a[:2] for a in audit(engine, pid)] == [(None, "authorized"), ("authorized", "voided")]


def test_partial_then_partial_then_rest(session: Session, engine: Engine, parties: Parties) -> None:
    pid = authorize(session, parties)
    capture(session, parties, pid)

    p = refund(session, parties, pid, 20_000)
    assert (p.status, p.refunded_paise) == (S.PARTIALLY_REFUNDED, 20_000)
    p = refund(session, parties, pid, 10_000)
    assert (p.status, p.refunded_paise) == (S.PARTIALLY_REFUNDED, 30_000)
    p = refund(session, parties, pid, None)  # None = "refund the rest"
    assert (p.status, p.refunded_paise) == (S.REFUNDED, AMOUNT)

    # Each refund is its own balanced pair: merchant -R, customer +R.
    refunds = [(acct, amt) for acct, amt, kind in entries(engine, pid) if kind == EntryKind.REFUND]
    m, c = parties.merchant, parties.customer
    assert sorted(refunds, key=lambda e: (e[1], e[0])) == sorted(
        [(m, -20_000), (c, 20_000), (m, -10_000), (c, 10_000), (m, -20_000), (c, 20_000)],
        key=lambda e: (e[1], e[0]),
    )
    # Everyone is back to zero; every payment's entries sum to zero.
    assert balance(engine, parties.customer) == 0
    assert balance(engine, parties.merchant) == 0
    assert sum(e[1] for e in entries(engine, pid)) == 0
    assert [a[:2] for a in audit(engine, pid)] == [
        (None, "authorized"),
        ("authorized", "captured"),
        ("captured", "partially_refunded"),
        ("partially_refunded", "partially_refunded"),
        ("partially_refunded", "refunded"),
    ]


def test_explicit_amount_equal_to_rest_is_a_full_refund(
    session: Session, engine: Engine, parties: Parties
) -> None:
    pid = authorize(session, parties)
    capture(session, parties, pid)
    refund(session, parties, pid, 1)
    assert refund(session, parties, pid, AMOUNT - 1).status is S.REFUNDED


def test_refund_without_amount_refunds_everything(
    session: Session, engine: Engine, parties: Parties
) -> None:
    pid = authorize(session, parties)
    capture(session, parties, pid)
    p = refund(session, parties, pid, None)
    assert (p.status, p.refunded_paise) == (S.REFUNDED, AMOUNT)
    assert balance(engine, parties.customer) == 0


def test_get_payment_returns_entries(session: Session, parties: Parties) -> None:
    pid = authorize(session, parties)
    capture(session, parties, pid)
    with session.begin():
        result = svc.get_payment(session, payment_id=pid, merchant_id=parties.merchant)
    assert result.payment.id == pid
    assert [(e.amount_paise, e.kind) for e in result.entries] == [
        (-AMOUNT, EntryKind.CAPTURE),
        (AMOUNT, EntryKind.CAPTURE),
    ]


# ------------------------------------------------------------- errors


def assert_unchanged(
    engine: Engine, pid: uuid.UUID, before: tuple[str, int], n_entries: int, n_audit: int
) -> None:
    assert stored(engine, pid) == before
    assert len(entries(engine, pid)) == n_entries
    assert len(audit(engine, pid)) == n_audit


@pytest.mark.parametrize(
    ("setup", "op", "message"),
    [
        ("captured", "capture", "cannot capture a payment that is captured"),
        ("captured", "void", "cannot void a payment that is captured"),
        ("voided", "capture", "cannot capture a payment that is voided"),
        ("voided", "refund", "cannot fully refund a payment that is voided"),
        ("authorized", "refund", "cannot fully refund a payment that is authorized"),
        ("refunded", "refund", "cannot fully refund a payment that is refunded"),
        ("refunded", "refund_1", "cannot partially refund a payment that is refunded"),
        ("refunded", "void", "cannot void a payment that is refunded"),
    ],
)
def test_invalid_transitions_change_nothing(
    session: Session, engine: Engine, parties: Parties, setup: str, op: str, message: str
) -> None:
    pid = authorize(session, parties)
    if setup in ("captured", "refunded"):
        capture(session, parties, pid)
    if setup == "refunded":
        refund(session, parties, pid, None)
    if setup == "voided":
        void(session, parties, pid)
    before, n_e, n_a = stored(engine, pid), len(entries(engine, pid)), len(audit(engine, pid))

    ops: dict[str, Callable[[], object]] = {
        "capture": lambda: capture(session, parties, pid),
        "void": lambda: void(session, parties, pid),
        "refund": lambda: refund(session, parties, pid, None),
        "refund_1": lambda: refund(session, parties, pid, 1),
    }
    with pytest.raises(InvalidTransition, match=message):
        ops[op]()

    assert_unchanged(engine, pid, before, n_e, n_a)


@pytest.mark.parametrize(
    ("first", "amount", "code"),
    [
        (0, AMOUNT + 1, "refund_exceeds_available"),
        (30_000, 20_001, "refund_exceeds_available"),
        (0, 0, "invalid_amount"),
        (0, -100, "invalid_amount"),
    ],
)
def test_bad_refund_amounts_change_nothing(
    session: Session, engine: Engine, parties: Parties, first: int, amount: int, code: str
) -> None:
    pid = authorize(session, parties)
    capture(session, parties, pid)
    if first:
        refund(session, parties, pid, first)
    before, n_e, n_a = stored(engine, pid), len(entries(engine, pid)), len(audit(engine, pid))

    with pytest.raises(DomainError) as exc_info:
        refund(session, parties, pid, amount)
    assert exc_info.value.code == code

    assert_unchanged(engine, pid, before, n_e, n_a)


def test_refund_error_message_says_what_is_left(session: Session, parties: Parties) -> None:
    pid = authorize(session, parties)
    capture(session, parties, pid)
    refund(session, parties, pid, 30_000)
    with pytest.raises(svc.RefundExceedsAvailable, match="20001 paise exceeds the 20000 paise"):
        refund(session, parties, pid, 20_001)


@pytest.mark.parametrize("amount", [0, -1])
def test_authorize_rejects_non_positive_amount(
    session: Session, parties: Parties, amount: int
) -> None:
    with pytest.raises(svc.InvalidAmount):
        authorize(session, parties, amount)


@pytest.mark.parametrize("bad", ["unknown_merchant", "unknown_customer", "swapped"])
def test_authorize_checks_accounts(
    session: Session, engine: Engine, parties: Parties, bad: str
) -> None:
    merchant, customer = parties.merchant, parties.customer
    if bad == "unknown_merchant":
        merchant = uuid.uuid4()
    elif bad == "unknown_customer":
        customer = uuid.uuid4()
    else:
        merchant, customer = customer, merchant  # right accounts, wrong roles

    with pytest.raises(svc.InvalidAccount), session.begin():
        svc.authorize(
            session, merchant_id=merchant, customer_id=customer, amount_paise=1, actor="t"
        )
    with engine.connect() as conn:
        n = conn.scalar(
            select(func.count()).select_from(Payment).where(Payment.customer_id == customer)
        )
    assert n == 0


@pytest.mark.parametrize("op", ["capture", "void", "refund", "get"])
def test_other_merchants_payment_is_not_found(
    session: Session, engine: Engine, parties: Parties, op: str
) -> None:
    pid = authorize(session, parties)
    other = Parties(insert_account(engine, "merchant"), parties.customer)

    ops: dict[str, Callable[[], object]] = {
        "capture": lambda: capture(session, other, pid),
        "void": lambda: void(session, other, pid),
        "refund": lambda: refund(session, other, pid, None),
        "get": lambda: svc.get_payment(session, payment_id=pid, merchant_id=other.merchant),
    }
    with pytest.raises(NotFound, match="payment not found"):
        ops[op]()


def test_unknown_payment_is_not_found(session: Session, parties: Parties) -> None:
    with pytest.raises(NotFound):
        capture(session, parties, uuid.uuid4())


# ------------------------------------------------------------- locking


def test_capture_waits_for_the_payment_row_lock(
    session: Session, engine: Engine, parties: Parties
) -> None:
    """Proves capture really takes FOR UPDATE: while another transaction holds
    the row, capture blocks, and gives up after ``lock_timeout_ms`` with
    55P03 as a DB error (not a DomainError: see services/payments.py)."""
    pid = authorize(session, parties)

    with row_locked(engine, pid):  # released after 10 s at most: no hang
        started = time.monotonic()
        with pytest.raises(DBAPIError) as exc_info, session.begin():
            svc.capture(
                session,
                payment_id=pid,
                merchant_id=parties.merchant,
                actor="t",
                lock_timeout_ms=200,
            )
        assert getattr(exc_info.value.orig, "sqlstate", None) == "55P03"
        assert 0.2 <= time.monotonic() - started < HOLD_AT_MOST_S / 2  # waited, then gave up

    assert capture(session, parties, pid).status is S.CAPTURED  # lock released: works now


def test_the_lock_timeout_applies_only_to_the_payment_lock(
    session: Session, parties: Parties
) -> None:
    """Later lock waits in the transaction (FK key-share locks, the deferred
    trigger at COMMIT) keep the previous lock_timeout."""
    pid = authorize(session, parties)
    with session.begin():
        before = session.scalar(text("SHOW lock_timeout"))
        svc.capture(
            session, payment_id=pid, merchant_id=parties.merchant, actor="t", lock_timeout_ms=123
        )
        after = session.scalar(text("SHOW lock_timeout"))
    assert before != "123ms"
    assert after == before
