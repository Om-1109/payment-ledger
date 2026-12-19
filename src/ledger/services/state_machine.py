"""Payment state machine: the only place that decides which status moves are legal.

Pure module: no database, no HTTP, no clock. Given a current status and an
action, it returns the next status or raises ``InvalidTransition``. Keeping it
pure means every rule can be unit-tested exhaustively, and the service layer
cannot invent a move by writing ``payment.status = ...`` itself.

    authorized         --capture-->        captured
    authorized         --void-->           voided
    captured           --refund_partial--> partially_refunded
    captured           --refund_full-->    refunded
    partially_refunded --refund_partial--> partially_refunded
    partially_refunded --refund_full-->    refunded
    refunded, voided: terminal (no moves out)

Whether a refund is partial or full depends on amounts, which the service
layer works out (under the payment's row lock) before calling ``transition``.
Authorize is not an action here: it creates a payment in ``INITIAL_STATUS``.
"""

import enum
from collections.abc import Mapping
from types import MappingProxyType

from ledger.services.errors import Conflict


class PaymentStatus(enum.StrEnum):
    AUTHORIZED = "authorized"
    CAPTURED = "captured"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"
    VOIDED = "voided"


class PaymentAction(enum.StrEnum):
    CAPTURE = "capture"
    VOID = "void"
    REFUND_PARTIAL = "refund_partial"
    REFUND_FULL = "refund_full"

    @property
    def verb(self) -> str:
        """Human wording for error messages ("cannot fully refund a ...")."""
        return _VERBS[self]


_VERBS: Mapping[PaymentAction, str] = MappingProxyType(
    {
        PaymentAction.CAPTURE: "capture",
        PaymentAction.VOID: "void",
        PaymentAction.REFUND_PARTIAL: "partially refund",
        PaymentAction.REFUND_FULL: "fully refund",
    }
)


INITIAL_STATUS = PaymentStatus.AUTHORIZED

# Read-only so no caller can add a move at runtime.
_TRANSITIONS: Mapping[tuple[PaymentStatus, PaymentAction], PaymentStatus] = MappingProxyType(
    {
        (PaymentStatus.AUTHORIZED, PaymentAction.CAPTURE): PaymentStatus.CAPTURED,
        (PaymentStatus.AUTHORIZED, PaymentAction.VOID): PaymentStatus.VOIDED,
        (PaymentStatus.CAPTURED, PaymentAction.REFUND_PARTIAL): PaymentStatus.PARTIALLY_REFUNDED,
        (PaymentStatus.CAPTURED, PaymentAction.REFUND_FULL): PaymentStatus.REFUNDED,
        (
            PaymentStatus.PARTIALLY_REFUNDED,
            PaymentAction.REFUND_PARTIAL,
        ): PaymentStatus.PARTIALLY_REFUNDED,
        (PaymentStatus.PARTIALLY_REFUNDED, PaymentAction.REFUND_FULL): PaymentStatus.REFUNDED,
    }
)


class InvalidTransition(Conflict):
    """The action is not allowed from the current status (the API maps this to 409)."""

    code = "invalid_transition"

    def __init__(self, current: PaymentStatus, action: PaymentAction) -> None:
        self.current = current
        self.action = action
        super().__init__(f"cannot {action.verb} a payment that is {current.value}")


def transition(current: PaymentStatus, action: PaymentAction) -> PaymentStatus:
    """Return the status after ``action``, or raise ``InvalidTransition``."""
    try:
        return _TRANSITIONS[(current, action)]
    except KeyError:
        raise InvalidTransition(current, action) from None


def is_terminal(status: PaymentStatus) -> bool:
    """True if no action can move a payment out of ``status``."""
    return not any(src == status for src, _ in _TRANSITIONS)
