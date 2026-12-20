"""Ledger invariants that must hold after ANY sequence of payment operations.

Used by the property tests (sequential and concurrent), via
``tests/integration/invariants.assert_invariants``. It lives in the package,
not in ``tests/``, so code that ships in the image can reuse it. Split in two:

- ``load_snapshot`` reads everything about a set of payments from Postgres in
  ONE snapshot (REPEATABLE READ), so the checks never see half of a commit.
- ``problems`` is a pure function over that snapshot. Being pure, it is
  unit-tested on hand-made broken data (``tests/unit/test_invariants.py``):
  a checker that is itself wrong would pass everything silently.

The invariants, per payment:

1. its ledger entries sum to 0 (double-entry);
2. ``refunded_paise`` equals the refund credited to the customer, and the
   merchant was debited the same amount;
3. postings match ADR 0003: captured-or-later payments have exactly one
   capture pair (customer -A, merchant +A); authorized/voided have no entries;
4. ``status`` agrees with ``refunded_paise``;
5. the audit log forms one valid chain NULL -> authorized -> ... -> status.

And globally: 6. the sum of ALL ledger entries (= the sum of every account's
balance) is 0.

Why the audit check is a chain and not "the latest row by time": ``at`` is
``now()``, the time the *transaction started*. Under concurrency, a request
can start, wait on the payment's row lock, and commit after another request
that started later, so its row gets the earlier ``at``. Ordering by time would
report false violations. Instead we check that the rows, as a set, form one
legal path ending at the current status.
"""

import itertools
import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field

from sqlalchemy import Connection, Engine, func, select

from ledger.models import AuditLog, EntryKind, LedgerEntry, Payment
from ledger.services.balance import to_paise
from ledger.services.state_machine import (
    INITIAL_STATUS,
    InvalidTransition,
    PaymentAction,
    PaymentStatus,
    transition,
)

S = PaymentStatus
Move = tuple[PaymentStatus | None, PaymentStatus]  # (from_status, to_status)

CAPTURED_OR_LATER = frozenset({S.CAPTURED, S.PARTIALLY_REFUNDED, S.REFUNDED})


@dataclass(frozen=True, slots=True)
class PaymentRow:
    id: uuid.UUID
    merchant_id: uuid.UUID
    customer_id: uuid.UUID
    amount_paise: int
    refunded_paise: int
    status: PaymentStatus


@dataclass(frozen=True, slots=True)
class Entry:
    account_id: uuid.UUID
    amount_paise: int
    kind: EntryKind


@dataclass(slots=True)
class Snapshot:
    payments: dict[uuid.UUID, PaymentRow]
    entries: dict[uuid.UUID, list[Entry]] = field(default_factory=dict)
    audit: dict[uuid.UUID, list[Move]] = field(default_factory=dict)
    ledger_total: int = 0
    missing: list[uuid.UUID] = field(default_factory=list)  # asked for, not in the DB


# ------------------------------------------------------------------ loading


def _repeatable_read(engine: Engine) -> Connection:
    return engine.connect().execution_options(isolation_level="REPEATABLE READ")


def _ledger_total(conn: Connection) -> int:
    return to_paise(conn.scalar(select(func.coalesce(func.sum(LedgerEntry.amount_paise), 0))))


def _load(conn: Connection, ids: list[uuid.UUID]) -> Snapshot:
    """Read these payments, their entries and audit rows (``ledger_total`` left 0)."""
    pay_rows = conn.execute(select(Payment.__table__).where(Payment.id.in_(ids))).all()
    entry_rows = conn.execute(
        select(
            LedgerEntry.payment_id,
            LedgerEntry.account_id,
            LedgerEntry.amount_paise,
            LedgerEntry.kind,
        ).where(LedgerEntry.payment_id.in_(ids))
    ).all()
    audit_rows = conn.execute(
        select(AuditLog.payment_id, AuditLog.from_status, AuditLog.to_status).where(
            AuditLog.payment_id.in_(ids)
        )
    ).all()

    payments = {
        r.id: PaymentRow(
            r.id, r.merchant_id, r.customer_id, r.amount_paise, r.refunded_paise, S(r.status)
        )
        for r in pay_rows
    }
    entries: dict[uuid.UUID, list[Entry]] = defaultdict(list)
    for pid, account_id, amount, kind in entry_rows:
        entries[pid].append(Entry(account_id, amount, EntryKind(kind)))
    audit: dict[uuid.UUID, list[Move]] = defaultdict(list)
    for pid, from_status, to_status in audit_rows:
        audit[pid].append((None if from_status is None else S(from_status), S(to_status)))
    return Snapshot(
        payments=payments,
        entries=dict(entries),
        audit=dict(audit),
        missing=[i for i in ids if i not in payments],
    )


def load_snapshot(engine: Engine, payment_ids: Collection[uuid.UUID]) -> Snapshot:
    with _repeatable_read(engine) as conn, conn.begin():
        snap = _load(conn, list(payment_ids))
        snap.ledger_total = _ledger_total(conn)
    return snap


@dataclass(slots=True)
class Report:
    """Result of ``check_all``: how much was checked and what was wrong."""

    payments_checked: int = 0
    problem_count: int = 0
    problems: list[str] = field(default_factory=list)  # the first ``keep`` of them

    @property
    def ok(self) -> bool:
        return self.problem_count == 0


def check_all(
    engine: Engine,
    *,
    merchant_id: uuid.UUID | None = None,
    batch_size: int = 1000,
    keep: int = 25,
) -> Report:
    """Check every payment (or one merchant's) plus the global ledger sum.

    One REPEATABLE READ transaction for the whole scan, so all batches and the
    global sum come from the same snapshot: safe to run while traffic is
    still committing. Payments are read in batches by id (keyset pagination,
    ``WHERE id > last``), so memory stays flat however big the table is.

    No separate check for entries or audit rows without a payment: both have
    a foreign key to ``payments``, so the database already rules them out.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    report = Report()

    def add(found: list[str]) -> None:
        report.problem_count += len(found)
        report.problems += found[: max(0, keep - len(report.problems))]

    with _repeatable_read(engine) as conn, conn.begin():
        last: uuid.UUID | None = None
        while True:
            query = select(Payment.id).order_by(Payment.id).limit(batch_size)
            if merchant_id is not None:
                query = query.where(Payment.merchant_id == merchant_id)
            if last is not None:
                query = query.where(Payment.id > last)
            ids = list(conn.scalars(query))
            if not ids:
                break
            add(problems(_load(conn, ids)))  # ledger_total is 0 here: checked once below
            report.payments_checked += len(ids)
            last = ids[-1]
        total = _ledger_total(conn)
    if total != 0:
        add([f"all ledger entries sum to {total}, not 0"])
    return report


# ------------------------------------------------------------------ pure checks


def problems(snap: Snapshot) -> list[str]:
    out = [f"payment {pid}: not found in the database" for pid in snap.missing]
    for pid, p in snap.payments.items():
        out += [f"payment {pid}: {msg}" for msg in payment_problems(p, snap.entries.get(pid, []))]
        out += [
            f"payment {pid}: audit: {msg}"
            for msg in audit_chain_problems(snap.audit.get(pid, []), p.status)
        ]
    if snap.ledger_total != 0:
        out.append(f"all ledger entries sum to {snap.ledger_total}, not 0")
    return out


def payment_problems(p: PaymentRow, entries: Sequence[Entry]) -> list[str]:
    out: list[str] = []
    total = sum(e.amount_paise for e in entries)
    if total != 0:
        out.append(f"entries sum to {total}, not 0")

    refunds = [e for e in entries if e.kind is EntryKind.REFUND]
    to_customer = sum(e.amount_paise for e in refunds if e.account_id == p.customer_id)
    from_merchant = sum(e.amount_paise for e in refunds if e.account_id == p.merchant_id)
    if to_customer != p.refunded_paise or from_merchant != -p.refunded_paise:
        out.append(
            f"refunded_paise={p.refunded_paise} but refund entries credit the customer "
            f"{to_customer} and debit the merchant {-from_merchant}"
        )
    if any(e.account_id not in (p.customer_id, p.merchant_id) for e in entries):
        out.append("has an entry for an account that is not this payment's merchant or customer")

    captures = sorted(
        (e.account_id, e.amount_paise) for e in entries if e.kind is EntryKind.CAPTURE
    )
    expected_captures = (
        sorted([(p.customer_id, -p.amount_paise), (p.merchant_id, p.amount_paise)])
        if p.status in CAPTURED_OR_LATER
        else []
    )
    if captures != expected_captures:
        out.append(f"status {p.status} but capture entries are {captures}")

    out += status_problems(p.status, p.amount_paise, p.refunded_paise)
    return out


def status_problems(status: PaymentStatus, amount: int, refunded: int) -> list[str]:
    ok = {
        S.REFUNDED: refunded == amount,
        S.PARTIALLY_REFUNDED: 0 < refunded < amount,
    }.get(status, refunded == 0)
    return [] if ok else [f"status {status} does not match refunded_paise={refunded}/{amount}"]


# Position of each status along the only possible path. Rows are sorted by
# where their move starts; a self-loop (partial refund after partial refund)
# goes before the move that leaves that status.
_RANK: dict[PaymentStatus | None, int] = {
    None: 0,
    S.AUTHORIZED: 1,
    S.CAPTURED: 2,
    S.PARTIALLY_REFUNDED: 3,
}


def _is_legal(move: Move) -> bool:
    src, dst = move
    if src is None:
        return dst == INITIAL_STATUS
    for action in PaymentAction:
        try:
            if transition(src, action) == dst:
                return True
        except InvalidTransition:
            continue
    return False


def audit_chain_problems(moves: Sequence[Move], status: PaymentStatus) -> list[str]:
    """Do these audit rows, as a set, form one legal path ending at ``status``?

    If the rows form a legal path at all, sorting them puts them in that path's
    order (see ``_RANK``). We then check the sorted list step by step, so a
    pass means a real path made of exactly these rows.
    """
    if not moves:
        return ["no audit rows"]
    chain = sorted(moves, key=lambda m: (_RANK.get(m[0], 99), m[0] != m[1]))
    out = [f"illegal move {m[0]} -> {m[1]}" for m in chain if not _is_legal(m)]
    if chain[0][0] is not None:
        out.append(f"first row starts from {chain[0][0]}, not from nothing")
    if sum(m[0] is None for m in chain) > 1:
        out.append("more than one creation row")
    out += [
        f"broken chain: {a[1]} is followed by a move from {b[0]}"
        for a, b in itertools.pairwise(chain)
        if a[1] != b[0]
    ]
    if chain[-1][1] != status:
        out.append(f"chain ends at {chain[-1][1]} but the payment is {status}")
    return out
