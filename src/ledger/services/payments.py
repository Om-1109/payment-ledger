"""Payment operations: authorize, capture, refund, void, and reading a payment.

Transactions: these functions do NOT begin or commit. The caller wraps them
in ``with session.begin():`` together with the idempotency-key claim, so the
key, the status change, the ledger entries and the audit row all commit
together or not at all (one transaction per request).

Locking (READ COMMITTED, Postgres's default):
- capture / refund / void start with ``SELECT ... FOR UPDATE`` on the payment
  row. A second request for the same payment waits there until the first
  commits, then reads the row *as the first one left it*. So "check status,
  then change it" can't interleave: no double capture, no over-refund.
- Accounts are not locked. Balances are derived (no row to update), and
  inserting ledger entries never conflicts. The FKs take a light KEY SHARE
  lock on the account rows by themselves.
- The wait for the payment row lock is bounded by ``lock_timeout_ms``
  (``PAYMENT_LOCK_TIMEOUT_MS``, default 2 s). Past it Postgres raises 55P03,
  which is deliberately *not* caught here: the whole transaction rolls back,
  idempotency key included, and the API answers 409 ``concurrency_conflict``
  + ``Retry-After``. A DomainError would be stored on the key and replayed
  forever; this way a retry runs for real (Week 3 D6).
- Lock order is always: idempotency key -> payment -> (future) accounts by
  ascending id. Every transaction takes locks in that order, so two can never
  wait on each other in a cycle, which is what a deadlock is.

Ledger postings (ADR 0003). Each movement sums to zero on its own:
- authorize, void: no entries (nothing has moved yet / nothing to undo)
- capture A:       customer -A, merchant +A      (kind=capture)
- refund R:        merchant -R, customer +R      (kind=refund)
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger.models import Account, AuditLog, EntryKind, LedgerEntry, OwnerType, Payment
from ledger.services.errors import NotFound, Unprocessable
from ledger.services.locking import local_lock_timeout
from ledger.services.state_machine import (
    INITIAL_STATUS,
    PaymentAction,
    PaymentStatus,
    transition,
)


class InvalidAmount(Unprocessable):
    code = "invalid_amount"


class InvalidAccount(Unprocessable):
    code = "invalid_account"


class RefundExceedsAvailable(Unprocessable):
    code = "refund_exceeds_available"


@dataclass(frozen=True, slots=True)
class PaymentWithEntries:
    payment: Payment
    entries: list[LedgerEntry]


def authorize(
    session: Session,
    *,
    merchant_id: uuid.UUID,
    customer_id: uuid.UUID,
    amount_paise: int,
    actor: str,
) -> Payment:
    """Create a payment in ``authorized``. Posts no ledger entries."""
    if amount_paise <= 0:
        raise InvalidAmount("amount_paise must be a positive integer")
    _require_account(session, merchant_id, OwnerType.MERCHANT)
    _require_account(session, customer_id, OwnerType.CUSTOMER)

    payment = Payment(
        merchant_id=merchant_id,
        customer_id=customer_id,
        amount_paise=amount_paise,
        refunded_paise=0,
        status=INITIAL_STATUS,
    )
    session.add(payment)
    session.flush()  # INSERT now, so payment.id exists for the audit row
    _audit(session, payment, None, actor)
    return payment


def capture(
    session: Session,
    *,
    payment_id: uuid.UUID,
    merchant_id: uuid.UUID,
    actor: str,
    lock_timeout_ms: int,
) -> Payment:
    """Take the full authorized amount: customer -A, merchant +A."""
    payment = _lock_payment(session, payment_id, merchant_id, lock_timeout_ms)
    new_status = transition(payment.status, PaymentAction.CAPTURE)
    amount = payment.amount_paise
    _post(
        session,
        payment,
        EntryKind.CAPTURE,
        debit=payment.customer_id,
        credit=payment.merchant_id,
        amount=amount,
    )
    return _move(session, payment, new_status, actor)


def void(
    session: Session,
    *,
    payment_id: uuid.UUID,
    merchant_id: uuid.UUID,
    actor: str,
    lock_timeout_ms: int,
) -> Payment:
    """Cancel an authorization. Posts no entries: nothing was posted at authorize."""
    payment = _lock_payment(session, payment_id, merchant_id, lock_timeout_ms)
    new_status = transition(payment.status, PaymentAction.VOID)
    return _move(session, payment, new_status, actor)


def refund(
    session: Session,
    *,
    payment_id: uuid.UUID,
    merchant_id: uuid.UUID,
    amount_paise: int | None,
    actor: str,
    lock_timeout_ms: int,
) -> Payment:
    """Refund ``amount_paise``, or everything still refundable if it is None.

    Order of checks: state first (409: e.g. refunding a voided payment is
    wrong whatever the amount), then the amount (422).
    """
    payment = _lock_payment(session, payment_id, merchant_id, lock_timeout_ms)
    available = payment.amount_paise - payment.refunded_paise
    requested = available if amount_paise is None else amount_paise

    action = PaymentAction.REFUND_FULL if requested == available else PaymentAction.REFUND_PARTIAL
    new_status = transition(payment.status, action)

    if requested <= 0:
        raise InvalidAmount("amount_paise must be a positive integer")
    if requested > available:
        raise RefundExceedsAvailable(
            f"refund of {requested} paise exceeds the {available} paise still refundable"
        )

    _post(
        session,
        payment,
        EntryKind.REFUND,
        debit=payment.merchant_id,
        credit=payment.customer_id,
        amount=requested,
    )
    payment.refunded_paise += requested
    return _move(session, payment, new_status, actor)


def get_payment(
    session: Session, *, payment_id: uuid.UUID, merchant_id: uuid.UUID
) -> PaymentWithEntries:
    """Read a payment and its ledger entries (no lock: a plain consistent read)."""
    payment = session.scalars(
        select(Payment).where(Payment.id == payment_id, Payment.merchant_id == merchant_id)
    ).one_or_none()
    if payment is None:
        raise NotFound("payment not found")
    entries = session.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.payment_id == payment_id)
        .order_by(LedgerEntry.created_at, LedgerEntry.amount_paise)
    ).all()
    return PaymentWithEntries(payment=payment, entries=list(entries))


# ---------------------------------------------------------------- helpers


def _lock_payment(
    session: Session, payment_id: uuid.UUID, merchant_id: uuid.UUID, lock_timeout_ms: int
) -> Payment:
    """SELECT ... FOR UPDATE the merchant's payment, or 404.

    Waits at most ``lock_timeout_ms`` for another transaction holding the row,
    then raises 55P03 (a ``DBAPIError``, on purpose: see the module docstring).

    Filtering by merchant_id in the WHERE (not after loading) means we never
    lock another merchant's row, and "not yours" looks exactly like "doesn't
    exist", so payment ids can't be probed across merchants.
    populate_existing: if this Session already held the object, overwrite it
    with the row as read under the lock, not a stale copy.
    """
    with local_lock_timeout(session, lock_timeout_ms):
        payment = session.scalars(
            select(Payment)
            .where(Payment.id == payment_id, Payment.merchant_id == merchant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
    if payment is None:
        raise NotFound("payment not found")
    return payment


def _require_account(session: Session, account_id: uuid.UUID, owner_type: OwnerType) -> None:
    account = session.get(Account, account_id)
    if account is None or account.owner_type != owner_type:
        raise InvalidAccount(
            f"{owner_type.value}_id must be an existing {owner_type.value} account"
        )


def _post(
    session: Session,
    payment: Payment,
    kind: EntryKind,
    *,
    debit: uuid.UUID,
    credit: uuid.UUID,
    amount: int,
) -> None:
    """One balanced movement: ``debit`` loses ``amount``, ``credit`` gains it."""
    session.add_all(
        [
            LedgerEntry(payment_id=payment.id, account_id=debit, amount_paise=-amount, kind=kind),
            LedgerEntry(payment_id=payment.id, account_id=credit, amount_paise=amount, kind=kind),
        ]
    )


def _move(session: Session, payment: Payment, new_status: PaymentStatus, actor: str) -> Payment:
    old_status = payment.status
    payment.status = new_status
    session.flush()  # UPDATE now, so CHECK violations surface here, not at commit
    _audit(session, payment, old_status, actor)
    return payment


def _audit(
    session: Session, payment: Payment, from_status: PaymentStatus | None, actor: str
) -> None:
    session.add(
        AuditLog(
            payment_id=payment.id, from_status=from_status, to_status=payment.status, actor=actor
        )
    )
    session.flush()
