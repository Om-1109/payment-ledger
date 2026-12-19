"""The invariant checker itself, on hand-made data (no database).

A property test is only as good as its checks. If ``problems()`` had a bug
that made it always return [], every property test would pass while proving
nothing. So: one healthy snapshot that must pass, then each invariant broken
on purpose, and each must be reported.
"""

import uuid
from dataclasses import replace

import pytest

from ledger.models import EntryKind
from ledger.services.state_machine import PaymentStatus
from tests.integration.invariants import (
    Entry,
    Move,
    PaymentRow,
    Snapshot,
    audit_chain_problems,
    problems,
    status_problems,
)

S = PaymentStatus
CAP, REF = EntryKind.CAPTURE, EntryKind.REFUND
MERCHANT, CUSTOMER, STRANGER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
PID = uuid.uuid4()
A = 10_000


def payment(status: PaymentStatus = S.PARTIALLY_REFUNDED, refunded: int = 3_000) -> PaymentRow:
    return PaymentRow(PID, MERCHANT, CUSTOMER, A, refunded, status)


def healthy_entries(refunds: list[int] | None = None) -> list[Entry]:
    out = [Entry(CUSTOMER, -A, CAP), Entry(MERCHANT, A, CAP)]
    for r in [3_000] if refunds is None else refunds:
        out += [Entry(MERCHANT, -r, REF), Entry(CUSTOMER, r, REF)]
    return out


HEALTHY_AUDIT: list[Move] = [
    (None, S.AUTHORIZED),
    (S.AUTHORIZED, S.CAPTURED),
    (S.CAPTURED, S.PARTIALLY_REFUNDED),
]


def snapshot(
    p: PaymentRow | None = None,
    entries: list[Entry] | None = None,
    audit: list[Move] | None = None,
    total: int = 0,
) -> Snapshot:
    p = p or payment()
    return Snapshot(
        payments={PID: p},
        entries={PID: healthy_entries() if entries is None else entries},
        audit={PID: HEALTHY_AUDIT if audit is None else audit},
        ledger_total=total,
    )


def test_a_healthy_snapshot_has_no_problems() -> None:
    assert problems(snapshot()) == []


def test_healthy_authorized_and_voided_payments_have_no_entries() -> None:
    cases: list[tuple[PaymentStatus, list[Move]]] = [
        (S.AUTHORIZED, [(None, S.AUTHORIZED)]),
        (S.VOIDED, [(None, S.AUTHORIZED), (S.AUTHORIZED, S.VOIDED)]),
    ]
    for status, audit in cases:
        assert problems(snapshot(payment(status, 0), [], audit)) == []


def _single(snap: Snapshot, expected: str) -> None:
    found = problems(snap)
    assert any(expected in f for f in found), found


def test_unbalanced_entries_are_reported() -> None:
    entries = healthy_entries()
    entries[-1] = Entry(CUSTOMER, 2_999, REF)  # one leg off by a paisa
    _single(snapshot(entries=entries), "entries sum to -1")


def test_refunded_paise_out_of_step_with_refund_entries() -> None:
    # Balanced and status-consistent, but the stored total disagrees with the ledger.
    _single(snapshot(p=payment(refunded=4_000)), "refunded_paise=4000")


def test_refund_entries_to_the_wrong_side_are_reported() -> None:
    entries = [*healthy_entries([]), Entry(MERCHANT, 3000, REF), Entry(CUSTOMER, -3000, REF)]
    _single(snapshot(entries=entries), "refunded_paise=3000")


def test_entry_for_an_unrelated_account() -> None:
    entries = [*healthy_entries(), Entry(STRANGER, 5, REF), Entry(CUSTOMER, -5, REF)]
    _single(snapshot(entries=entries), "not this payment's merchant or customer")


def test_missing_or_double_capture() -> None:
    _single(snapshot(entries=healthy_entries()[2:]), "capture entries")
    double = [*healthy_entries(), Entry(CUSTOMER, -A, CAP), Entry(MERCHANT, A, CAP)]
    _single(snapshot(entries=double), "capture entries")


def test_captured_entries_on_a_voided_payment() -> None:
    audit: list[Move] = [(None, S.AUTHORIZED), (S.AUTHORIZED, S.VOIDED)]
    _single(snapshot(payment(S.VOIDED, 0), healthy_entries([]), audit), "capture entries")


def test_ledger_total_not_zero() -> None:
    _single(snapshot(total=7), "all ledger entries sum to 7")


def test_payment_missing_from_db() -> None:
    snap = snapshot()
    snap.missing.append(uuid.uuid4())
    _single(snap, "not found in the database")


@pytest.mark.parametrize(
    ("status", "refunded", "ok"),
    [
        (S.AUTHORIZED, 0, True),
        (S.AUTHORIZED, 1, False),
        (S.CAPTURED, 0, True),
        (S.CAPTURED, 5, False),
        (S.VOIDED, 0, True),
        (S.PARTIALLY_REFUNDED, 1, True),
        (S.PARTIALLY_REFUNDED, 0, False),
        (S.PARTIALLY_REFUNDED, A, False),
        (S.REFUNDED, A, True),
        (S.REFUNDED, A - 1, False),
    ],
)
def test_status_matches_refunded(status: PaymentStatus, refunded: int, ok: bool) -> None:
    assert (status_problems(status, A, refunded) == []) is ok


# ------------------------------------------------------------ audit chain

LONG: list[Move] = [
    (None, S.AUTHORIZED),
    (S.AUTHORIZED, S.CAPTURED),
    (S.CAPTURED, S.PARTIALLY_REFUNDED),
    (S.PARTIALLY_REFUNDED, S.PARTIALLY_REFUNDED),
    (S.PARTIALLY_REFUNDED, S.PARTIALLY_REFUNDED),
    (S.PARTIALLY_REFUNDED, S.REFUNDED),
]


def test_chain_is_valid_in_any_row_order() -> None:
    # Row order from the DB means nothing (``at`` is the transaction start
    # time), so every order of a valid set must pass.
    assert audit_chain_problems(LONG, S.REFUNDED) == []
    assert audit_chain_problems(list(reversed(LONG)), S.REFUNDED) == []
    assert audit_chain_problems(LONG[3:] + LONG[:3], S.REFUNDED) == []


@pytest.mark.parametrize(
    ("moves", "status", "expected"),
    [
        ([], S.AUTHORIZED, "no audit rows"),
        (LONG, S.PARTIALLY_REFUNDED, "chain ends at refunded"),
        (LONG[:2] + LONG[3:], S.REFUNDED, "broken chain"),  # skipped captured -> partial
        (LONG[1:], S.REFUNDED, "not from nothing"),
        ([*LONG[:2], (S.CAPTURED, S.VOIDED)], S.VOIDED, "illegal move captured -> voided"),
        ([(None, S.CAPTURED)], S.CAPTURED, "illegal move None -> captured"),
        ([(None, S.AUTHORIZED), (None, S.AUTHORIZED)], S.AUTHORIZED, "more than one creation"),
        ([*LONG, (S.REFUNDED, S.REFUNDED)], S.REFUNDED, "illegal move refunded -> refunded"),
    ],
)
def test_broken_chains_are_reported(
    moves: list[Move], status: PaymentStatus, expected: str
) -> None:
    found = audit_chain_problems(moves, status)
    assert any(expected in f for f in found), found


def test_snapshot_reports_audit_problems_with_the_payment_id() -> None:
    found = problems(replace(snapshot(), audit={PID: HEALTHY_AUDIT[:2]}))
    assert any(str(PID) in f and "audit" in f for f in found), found
