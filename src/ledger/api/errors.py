"""Turn every failure into one JSON error shape with a deliberate HTTP status.

Shape (all errors, including FastAPI's own 404/422):

    {"error": {"code": "invalid_transition", "message": "cannot void a payment that is captured"}}

Validation errors also carry ``details`` (FastAPI's per-field list).

Why this matters for a payments API:
- Clients branch on ``code`` (stable) to decide whether to retry, fix the
  request, or give up. A bare 500 tells them nothing, so they guess.
- Handlers commit inside ``with session.begin():``. A COMMIT that fails
  (e.g. the deferred sum-to-zero trigger) raises *out of the handler*, before
  any response is built; the handlers below turn that exception into an error
  response. So a failed commit can never produce a 2xx.
- 500 responses never include the DB's error text (it can leak table names
  or data); the full error goes to the server log instead.
"""

import logging
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException

from ledger.metrics import record_error_code
from ledger.services.errors import (
    Conflict,
    DomainError,
    NotFound,
    RateLimited,
    Unauthenticated,
    Unprocessable,
)

logger = logging.getLogger(__name__)

# Raised by deferred triggers (RAISE ... USING CONSTRAINT): 0002 and 0004.
LEDGER_BALANCED_CONSTRAINT = "ledger_entries_payment_balanced"
IDEMPOTENCY_STORED_CONSTRAINT = "idempotency_keys_response_stored"


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    status_code: int
    code: str
    message: str
    retry_after_s: int | None = None  # set for errors where retrying may succeed
    www_authenticate: str | None = None  # set on 401s (RFC 6750)


INTERNAL = ErrorSpec(500, "internal_error", "internal server error")


def classify_db_error(sqlstate: str | None, constraint_name: str | None) -> ErrorSpec:
    """Map a Postgres SQLSTATE (+ constraint name) to an API error. Pure, unit-tested."""
    match sqlstate:
        case "23514" if constraint_name == LEDGER_BALANCED_CONSTRAINT:
            # Unbalanced ledger = our bug, not the client's. 500, but named.
            return ErrorSpec(500, "ledger_invariant_violated", "ledger entries did not balance")
        case "23514" if constraint_name == IDEMPOTENCY_STORED_CONSTRAINT:
            # A key committed without its response: our bug.
            return ErrorSpec(500, "idempotency_invariant_violated", "response was not stored")
        case "23001":
            # UPDATE/DELETE of the ledger or audit log, or overwriting a stored
            # idempotent response: always a bug.
            return ErrorSpec(500, "immutable_record_modified", "an immutable record was modified")
        case "23514":
            # A CHECK (e.g. refunded_paise <= amount_paise) caught a state the
            # service should have rejected first, most likely a lost race.
            return ErrorSpec(409, "constraint_violation", "request conflicts with current state")
        case "23505":
            return ErrorSpec(409, "duplicate", "resource already exists")
        case "23503":
            return ErrorSpec(422, "invalid_reference", "a referenced resource does not exist")
        case "40P01" | "40001" | "55P03":
            # Deadlock / serialization failure / lock timeout: transient, safe to retry.
            return ErrorSpec(409, "concurrency_conflict", "concurrent request, retry", 1)
        case str() as s if s.startswith("08"):
            return ErrorSpec(503, "database_unavailable", "database unavailable", 1)
        case None:
            # No SQLSTATE at all: the driver never reached the server.
            return ErrorSpec(503, "database_unavailable", "database unavailable", 1)
        case _:
            return INTERNAL


_DOMAIN_STATUS: dict[type[DomainError], int] = {
    Unauthenticated: status.HTTP_401_UNAUTHORIZED,
    NotFound: status.HTTP_404_NOT_FOUND,
    Conflict: status.HTTP_409_CONFLICT,
    Unprocessable: status.HTTP_422_UNPROCESSABLE_CONTENT,
    RateLimited: status.HTTP_429_TOO_MANY_REQUESTS,
}


def domain_status(exc: DomainError) -> int:
    """HTTP status for a domain error, using its nearest mapped base class."""
    for cls in type(exc).__mro__:
        if cls in _DOMAIN_STATUS:
            return _DOMAIN_STATUS[cls]
    return status.HTTP_500_INTERNAL_SERVER_ERROR


def domain_error_spec(exc: DomainError) -> ErrorSpec:
    challenge = None
    if isinstance(exc, Unauthenticated):
        # RFC 6750: a bare "Bearer" when no token was sent; error="invalid_token"
        # when one was sent but is unknown, malformed or revoked.
        challenge = 'Bearer error="invalid_token"' if exc.invalid_token else "Bearer"
    retry_after = exc.retry_after_s if isinstance(exc, RateLimited) else None
    return ErrorSpec(
        domain_status(exc),
        exc.code,
        exc.message,
        retry_after_s=retry_after,
        www_authenticate=challenge,
    )


def error_body(spec: ErrorSpec) -> dict[str, Any]:
    return {"error": {"code": spec.code, "message": spec.message}}


def error_response(spec: ErrorSpec, details: object = None) -> JSONResponse:
    body: dict[str, object] = {"code": spec.code, "message": spec.message}
    if details is not None:
        body["details"] = details
    headers: dict[str, str] = {}
    if spec.retry_after_s is not None:
        headers["Retry-After"] = str(spec.retry_after_s)
    if spec.www_authenticate is not None:
        headers["WWW-Authenticate"] = spec.www_authenticate
    return JSONResponse({"error": body}, status_code=spec.status_code, headers=headers or None)


_HTTP_CODES = {404: "not_found", 405: "method_not_allowed", 422: "validation_error"}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def on_domain_error(request: Request, exc: DomainError) -> JSONResponse:
        spec = domain_error_spec(exc)
        record_error_code(request, spec.code)
        return error_response(spec)

    @app.exception_handler(DBAPIError)
    async def on_db_error(request: Request, exc: DBAPIError) -> JSONResponse:
        sqlstate: str | None = getattr(exc.orig, "sqlstate", None)
        diag = getattr(exc.orig, "diag", None)
        constraint: str | None = getattr(diag, "constraint_name", None)
        spec = classify_db_error(sqlstate, constraint)
        log = logger.error if spec.status_code >= 500 else logger.info
        log(
            "db error on %s %s: sqlstate=%s constraint=%s -> %s %s",
            request.method,
            request.url.path,
            sqlstate,
            constraint,
            spec.status_code,
            spec.code,
            exc_info=spec.status_code >= 500,
        )
        record_error_code(request, spec.code)
        return error_response(spec)

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        spec = ErrorSpec(422, "validation_error", "request is invalid")
        record_error_code(request, spec.code)
        # Keep loc/msg/type; drop "input"/"ctx", which may echo request data back.
        details = [{k: e[k] for k in ("loc", "msg", "type") if k in e} for e in exc.errors()]
        return error_response(spec, jsonable_encoder(details))

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, "http_error")
        record_error_code(request, code)
        return error_response(ErrorSpec(exc.status_code, code, str(exc.detail)))

    @app.exception_handler(Exception)
    async def on_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
        record_error_code(request, INTERNAL.code)
        return error_response(INTERNAL)
