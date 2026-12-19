"""Unit tests for the payment state machine: every (status, action) pair.

The expected table is written out here independently of the module's own
table, so a typo in either one makes a test fail instead of agreeing with itself.
"""

import itertools

import pytest

from ledger.services.state_machine import (
    INITIAL_STATUS,
    InvalidTransition,
    PaymentAction,
    PaymentStatus,
    is_terminal,
    transition,
)

S = PaymentStatus
A = PaymentAction

ALLOWED: dict[tuple[PaymentStatus, PaymentAction], PaymentStatus] = {
    (S.AUTHORIZED, A.CAPTURE): S.CAPTURED,
    (S.AUTHORIZED, A.VOID): S.VOIDED,
    (S.CAPTURED, A.REFUND_PARTIAL): S.PARTIALLY_REFUNDED,
    (S.CAPTURED, A.REFUND_FULL): S.REFUNDED,
    (S.PARTIALLY_REFUNDED, A.REFUND_PARTIAL): S.PARTIALLY_REFUNDED,
    (S.PARTIALLY_REFUNDED, A.REFUND_FULL): S.REFUNDED,
}

ALL_PAIRS = list(itertools.product(PaymentStatus, PaymentAction))
FORBIDDEN = [pair for pair in ALL_PAIRS if pair not in ALLOWED]


def test_pairs_are_split_completely() -> None:
    # 5 statuses x 4 actions = 20 pairs: 6 allowed + 14 forbidden.
    assert len(ALL_PAIRS) == 20
    assert len(ALLOWED) == 6
    assert len(FORBIDDEN) == 14


@pytest.mark.parametrize(("current", "action"), list(ALLOWED))
def test_allowed_moves(current: PaymentStatus, action: PaymentAction) -> None:
    assert transition(current, action) is ALLOWED[(current, action)]


@pytest.mark.parametrize(("current", "action"), FORBIDDEN)
def test_forbidden_moves_raise(current: PaymentStatus, action: PaymentAction) -> None:
    with pytest.raises(InvalidTransition) as exc_info:
        transition(current, action)
    assert exc_info.value.current is current
    assert exc_info.value.action is action
    assert str(exc_info.value) == f"cannot {action.verb} a payment that is {current.value}"


def test_new_payments_start_authorized() -> None:
    assert INITIAL_STATUS is S.AUTHORIZED


@pytest.mark.parametrize("status", list(PaymentStatus))
def test_terminal_statuses(status: PaymentStatus) -> None:
    assert is_terminal(status) is (status in {S.REFUNDED, S.VOIDED})


def test_status_values_match_db_check() -> None:
    # These strings go into the VARCHAR + CHECK column in migration 0003.
    assert [s.value for s in PaymentStatus] == [
        "authorized",
        "captured",
        "partially_refunded",
        "refunded",
        "voided",
    ]


def test_every_action_has_a_verb() -> None:
    assert A.REFUND_FULL.verb == "fully refund"
    assert all(action.verb for action in PaymentAction)
