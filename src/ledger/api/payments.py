"""/v1/payments endpoints. HTTP only: parsing, idempotency plumbing, responses.

Every write endpoint follows the same shape:

    with session.begin():                  # ONE transaction
        run_idempotent(claim key -> run service -> store response)
    # COMMIT has succeeded here; only now is a response built.

If the COMMIT fails (deferred trigger, constraint), the exception leaves the
handler before any response exists and the error handlers turn it into a
clean JSON error; no 2xx can be sent for work that didn't commit.

Responses are serialised canonically (sorted keys, no spaces) so the first
response and every replay are byte-for-byte identical: JSONB doesn't keep key
order, so re-serialising the stored body any other way could differ.
Replays carry ``Idempotent-Replayed: true``.

Who is calling comes from the API key (``api/auth.py``), required by the
router itself: ``merchant_id`` is never read from the request. The audit
actor is the key (``api_key:<key_id>``).
"""

import json
import uuid
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response, status
from sqlalchemy.orm import Session

from ledger.api.auth import REQUIRE_MERCHANT, MerchantDep
from ledger.api.docs import (
    IDEMPOTENCY_KEY_DESCRIPTION,
    OptionalEmptyBody,
    OptionalRefundBody,
    PaymentCreateBody,
    PaymentIdPath,
)
from ledger.api.errors import domain_error_spec, error_body
from ledger.api.ratelimit import RATE_LIMIT
from ledger.api.schemas import (
    EmptyBody,
    ErrorOut,
    LedgerEntryOut,
    PaymentDetailOut,
    PaymentOut,
    RefundCreate,
)
from ledger.config import Settings
from ledger.db.session import get_session
from ledger.metrics import record_error_code
from ledger.models import Payment
from ledger.models.idempotency_key import MAX_KEY_LENGTH
from ledger.services import payments as svc
from ledger.services.errors import DomainError
from ledger.services.idempotency import (
    IdempotentResult,
    StoredResponse,
    request_hash,
    run_idempotent,
)

# Auth, then the rate limit (which depends on auth, so it can't run first).
router = APIRouter(
    prefix="/v1/payments", tags=["payments"], dependencies=[REQUIRE_MERCHANT, RATE_LIMIT]
)

SessionDep = Annotated[Session, Depends(get_session)]
IdempotencyKeyHeader = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=MAX_KEY_LENGTH,
        description=IDEMPOTENCY_KEY_DESCRIPTION,
    ),
]

ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorOut} for code in (401, 404, 409, 422, 429, 500, 503)
}


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


SettingsDep = Annotated[Settings, Depends(get_settings)]


def _canonical_response(request: Request, result: IdempotentResult) -> Response:
    if result.response.status_code >= 400:
        # A stored error (first time or replayed) bypasses the error handlers,
        # so tell the metrics its code here.
        record_error_code(request, result.response.body["error"]["code"])
    content = json.dumps(result.response.body, sort_keys=True, separators=(",", ":"))
    return Response(
        content=content,
        status_code=result.response.status_code,
        media_type="application/json",
        headers={"Idempotent-Replayed": "true" if result.replayed else "false"},
    )


def _render_error(exc: DomainError) -> StoredResponse:
    spec = domain_error_spec(exc)
    return StoredResponse(spec.status_code, error_body(spec))


def _payment_body(payment: Payment) -> dict[str, Any]:
    return PaymentOut.model_validate(payment).model_dump(mode="json")


def _run(
    request: Request,
    session: Session,
    settings: Settings,
    *,
    merchant_id: uuid.UUID,
    key: str,
    body: dict[str, Any],
    success_status: int,
    operation: Callable[[], Payment],
) -> Response:
    req_hash = request_hash(request.method, request.url.path, body)
    with session.begin():
        result = run_idempotent(
            session,
            merchant_id=merchant_id,
            key=key,
            request_hash=req_hash,
            wait_ms=settings.idempotency_wait_ms,
            operation=lambda: StoredResponse(success_status, _payment_body(operation())),
            render_error=_render_error,
        )
    return _canonical_response(request, result)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=PaymentOut,
    responses=ERRORS,
    summary="Authorize a payment (no money moves yet)",
)
def create_payment(
    body: PaymentCreateBody,
    merchant: MerchantDep,
    idempotency_key: IdempotencyKeyHeader,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    return _run(
        request,
        session,
        settings,
        merchant_id=merchant.merchant_id,
        key=idempotency_key,
        body=body.model_dump(mode="json"),
        success_status=status.HTTP_201_CREATED,
        operation=lambda: svc.authorize(
            session,
            merchant_id=merchant.merchant_id,
            customer_id=body.customer_id,
            amount_paise=body.amount_paise,
            actor=merchant.actor,
        ),
    )


@router.post(
    "/{payment_id}/capture",
    response_model=PaymentOut,
    responses=ERRORS,
    summary="Capture the full authorized amount",
)
def capture_payment(
    payment_id: PaymentIdPath,
    merchant: MerchantDep,
    idempotency_key: IdempotencyKeyHeader,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    body: OptionalEmptyBody = None,
) -> Response:
    return _run(
        request,
        session,
        settings,
        merchant_id=merchant.merchant_id,
        key=idempotency_key,
        body=(body or EmptyBody()).model_dump(mode="json"),  # no body == {}
        success_status=status.HTTP_200_OK,
        operation=lambda: svc.capture(
            session,
            payment_id=payment_id,
            merchant_id=merchant.merchant_id,
            actor=merchant.actor,
            lock_timeout_ms=settings.payment_lock_timeout_ms,
        ),
    )


@router.post(
    "/{payment_id}/refund",
    response_model=PaymentOut,
    responses=ERRORS,
    summary="Refund all (no amount) or part of a captured payment",
)
def refund_payment(
    payment_id: PaymentIdPath,
    merchant: MerchantDep,
    idempotency_key: IdempotencyKeyHeader,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    body: OptionalRefundBody = None,
) -> Response:
    refund = body or RefundCreate()  # no body == {} == refund everything left
    return _run(
        request,
        session,
        settings,
        merchant_id=merchant.merchant_id,
        key=idempotency_key,
        body=refund.model_dump(mode="json"),
        success_status=status.HTTP_200_OK,
        operation=lambda: svc.refund(
            session,
            payment_id=payment_id,
            merchant_id=merchant.merchant_id,
            amount_paise=refund.amount_paise,
            actor=merchant.actor,
            lock_timeout_ms=settings.payment_lock_timeout_ms,
        ),
    )


@router.post(
    "/{payment_id}/void",
    response_model=PaymentOut,
    responses=ERRORS,
    summary="Cancel an authorization before capture",
)
def void_payment(
    payment_id: PaymentIdPath,
    merchant: MerchantDep,
    idempotency_key: IdempotencyKeyHeader,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    body: OptionalEmptyBody = None,
) -> Response:
    return _run(
        request,
        session,
        settings,
        merchant_id=merchant.merchant_id,
        key=idempotency_key,
        body=(body or EmptyBody()).model_dump(mode="json"),  # no body == {}
        success_status=status.HTTP_200_OK,
        operation=lambda: svc.void(
            session,
            payment_id=payment_id,
            merchant_id=merchant.merchant_id,
            actor=merchant.actor,
            lock_timeout_ms=settings.payment_lock_timeout_ms,
        ),
    )


@router.get(
    "/{payment_id}",
    response_model=PaymentDetailOut,
    responses=ERRORS,
    summary="A payment and its ledger entries",
)
def get_payment(
    payment_id: PaymentIdPath,
    merchant: MerchantDep,
    session: SessionDep,
) -> PaymentDetailOut:
    with session.begin():
        # READ COMMITTED (the default) gives each statement its own snapshot, so a
        # refund committing between our two SELECTs could show refunded_paise
        # without its entries. REPEATABLE READ = one snapshot for the whole read.
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        result = svc.get_payment(session, payment_id=payment_id, merchant_id=merchant.merchant_id)
    return PaymentDetailOut(
        **PaymentOut.model_validate(result.payment).model_dump(),
        entries=[LedgerEntryOut.model_validate(e) for e in result.entries],
    )
