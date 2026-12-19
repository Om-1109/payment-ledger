"""Unit tests for mapping DB and domain errors to HTTP (no DB, no app)."""

import pytest

from ledger.api.errors import (
    IDEMPOTENCY_STORED_CONSTRAINT,
    LEDGER_BALANCED_CONSTRAINT,
    classify_db_error,
    domain_status,
)
from ledger.services.errors import Conflict, DomainError, NotFound, Unprocessable
from ledger.services.state_machine import InvalidTransition, PaymentAction, PaymentStatus


@pytest.mark.parametrize(
    ("sqlstate", "constraint", "status", "code"),
    [
        ("23514", LEDGER_BALANCED_CONSTRAINT, 500, "ledger_invariant_violated"),
        ("23514", "ck_payments_refunded_lte_amount", 409, "constraint_violation"),
        ("23514", IDEMPOTENCY_STORED_CONSTRAINT, 500, "idempotency_invariant_violated"),
        ("23001", None, 500, "immutable_record_modified"),
        ("23505", "uq_idempotency_keys_merchant_id", 409, "duplicate"),
        ("23503", "fk_payments_merchant_id_accounts", 422, "invalid_reference"),
        ("40P01", None, 409, "concurrency_conflict"),
        ("40001", None, 409, "concurrency_conflict"),
        ("55P03", None, 409, "concurrency_conflict"),
        ("08006", None, 503, "database_unavailable"),
        (None, None, 503, "database_unavailable"),
        ("42P01", None, 500, "internal_error"),  # undefined_table: our bug
    ],
)
def test_classify_db_error(
    sqlstate: str | None, constraint: str | None, status: int, code: str
) -> None:
    spec = classify_db_error(sqlstate, constraint)
    assert (spec.status_code, spec.code) == (status, code)


@pytest.mark.parametrize("sqlstate", ["40P01", "40001", "55P03", "08006", None])
def test_transient_errors_tell_client_to_retry(sqlstate: str | None) -> None:
    assert classify_db_error(sqlstate, None).retry_after_s == 1


@pytest.mark.parametrize("sqlstate", ["23514", "23001", "23505", "23503", "42P01"])
def test_permanent_errors_have_no_retry_hint(sqlstate: str) -> None:
    assert classify_db_error(sqlstate, LEDGER_BALANCED_CONSTRAINT).retry_after_s is None


def test_internal_message_never_echoes_db_text() -> None:
    assert classify_db_error("42P01", None).message == "internal server error"


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (NotFound("x"), 404),
        (Conflict("x"), 409),
        (Unprocessable("x"), 422),
        (InvalidTransition(PaymentStatus.VOIDED, PaymentAction.CAPTURE), 409),  # via Conflict
        (DomainError("x"), 500),  # unmapped base class: a bug, not the client's fault
    ],
)
def test_domain_status(exc: DomainError, status: int) -> None:
    assert domain_status(exc) == status


def test_invalid_transition_code() -> None:
    exc = InvalidTransition(PaymentStatus.CAPTURED, PaymentAction.VOID)
    assert exc.code == "invalid_transition"
    assert exc.message == "cannot void a payment that is captured"
