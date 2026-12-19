"""Idempotency keys: a retried request has no extra effect (ADR 0002).

Call ``run_idempotent`` inside the request's ``with session.begin():``. In
that one transaction it:

1. Claims the key: ``INSERT ... ON CONFLICT (merchant_id, key) DO NOTHING``,
   with ``lock_timeout`` set to the configured wait (default 2 s).
   - Inserted: this request owns the key. Go to 2.
   - Another *in-flight* transaction inserted the same key: Postgres makes
     our INSERT wait on the unique index until that transaction ends.
       * it commits    -> our INSERT does nothing; we replay its response
       * it rolls back -> our INSERT succeeds; we own the key after all
       * wait > limit  -> 55P03 -> IdempotencyKeyInProgress (409)
   - A *committed* row exists: compare hashes. Same request -> replay the
     stored response (the operation is NOT run). Different -> 422.
2. Runs the operation inside a SAVEPOINT.
   - Success: store its response on the key row.
   - DomainError (404/409/422 - deterministic, a retry would get the same
     answer): roll back to the savepoint (undoing any partial writes), keep
     the key, store the error response. Retries replay the same error.
   - Anything else (DB error, bug): propagate. The whole transaction rolls
     back, *including the key row*, so the client can retry for real.
3. The caller's COMMIT saves key + response + business writes atomically.

Why this is safe: the UNIQUE index lets exactly one transaction hold a given
key; there is no "check, then insert" gap for two requests to slip through.
And because the claim is part of the work's own transaction, a crash can't
leave a key stuck "in progress": Postgres rolls it back with everything else.
"""

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ledger.models import IdempotencyKey
from ledger.models.idempotency_key import MAX_KEY_LENGTH
from ledger.services.errors import Conflict, DomainError, Unprocessable

LOCK_NOT_AVAILABLE = "55P03"


class InvalidIdempotencyKey(Unprocessable):
    code = "invalid_idempotency_key"


class IdempotencyKeyReused(Unprocessable):
    code = "idempotency_key_reused"


class IdempotencyKeyInProgress(Conflict):
    code = "idempotency_key_in_progress"


@dataclass(frozen=True, slots=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]


@dataclass(frozen=True, slots=True)
class IdempotentResult:
    response: StoredResponse
    replayed: bool  # True: this is a stored response; the operation did not run now


def request_hash(method: str, path: str, body: Mapping[str, Any]) -> str:
    """sha256 over method, path and the body as canonical JSON.

    Canonical (sorted keys, no whitespace) so that the same request sent with
    different key order or spacing hashes the same. Method and path are
    included so reusing a key on a different endpoint counts as a different
    request.
    """
    canonical = json.dumps(
        {"method": method.upper(), "path": path, "body": body},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def validate_key(key: str) -> str:
    if not 1 <= len(key) <= MAX_KEY_LENGTH or not key.isprintable():
        raise InvalidIdempotencyKey(
            f"Idempotency-Key must be 1-{MAX_KEY_LENGTH} printable characters"
        )
    return key


def run_idempotent(
    session: Session,
    *,
    merchant_id: uuid.UUID,
    key: str,
    request_hash: str,
    wait_ms: int,
    operation: Callable[[], StoredResponse],
    render_error: Callable[[DomainError], StoredResponse],
) -> IdempotentResult:
    """Run ``operation`` at most once per (merchant_id, key). See module docstring."""
    validate_key(key)
    row_id = _claim(session, merchant_id, key, request_hash, wait_ms)

    if row_id is None:
        return IdempotentResult(_replay(session, merchant_id, key, request_hash), replayed=True)

    try:
        with session.begin_nested():  # SAVEPOINT: a DomainError undoes only the work
            response = operation()
    except DomainError as exc:
        response = render_error(exc)

    session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.id == row_id)
        .values(response_body=response.body, status_code=response.status_code)
    )
    return IdempotentResult(response, replayed=False)


def _claim(
    session: Session, merchant_id: uuid.UUID, key: str, req_hash: str, wait_ms: int
) -> uuid.UUID | None:
    """INSERT the key; return its id, or None if a committed row already exists."""
    # set_config(..., is_local=true) == SET LOCAL, but takes bind parameters.
    previous = session.scalar(select(func.current_setting("lock_timeout")))
    session.execute(select(func.set_config("lock_timeout", f"{wait_ms}ms", True)))
    try:
        row_id: uuid.UUID | None = session.execute(
            insert(IdempotencyKey)
            .values(merchant_id=merchant_id, key=key, request_hash=req_hash)
            .on_conflict_do_nothing(index_elements=["merchant_id", "key"])
            .returning(IdempotencyKey.id)
        ).scalar_one_or_none()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE:
            raise IdempotencyKeyInProgress(
                "a request with this Idempotency-Key is still being processed; retry later"
            ) from exc
        raise
    # The wait limit is for duplicate requests only, not for queueing on the
    # payment row lock later in this transaction.
    session.execute(select(func.set_config("lock_timeout", previous, True)))
    return row_id


def _replay(session: Session, merchant_id: uuid.UUID, key: str, req_hash: str) -> StoredResponse:
    row = session.execute(
        select(
            IdempotencyKey.request_hash, IdempotencyKey.status_code, IdempotencyKey.response_body
        ).where(IdempotencyKey.merchant_id == merchant_id, IdempotencyKey.key == key)
    ).one()
    if row.request_hash != req_hash:
        raise IdempotencyKeyReused("this Idempotency-Key was already used for a different request")
    # Committed rows always have a response (deferred trigger, migration 0004).
    if row.status_code is None or row.response_body is None:
        raise RuntimeError(f"idempotency key {key!r} has no stored response")
    return StoredResponse(status_code=row.status_code, body=row.response_body)
