"""Merchant authentication: ``Authorization: Bearer sk_...`` (ADR 0004).

Attached to whole routers (``APIRouter(dependencies=[...])``), so a new
endpoint is authenticated without having to remember to. Handlers that need to
know *who* is calling also take ``MerchantDep``; FastAPI runs the dependency
once per request and reuses its result.

**Transactions:** the key lookup runs in its own short, read-only
transaction, which commits before the handler's ``with session.begin():``
opens the write transaction. A Session can't begin a second transaction while
one is open, and the order "authenticate, (later: rate-limit), then the write
transaction" keeps rejected requests away from the write path, including the
idempotency key. A 401 is never stored as a replayable response.

Revocation takes effect for requests whose auth lookup starts after the
revoke commits.
"""

from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from ledger.db.session import get_session
from ledger.services import api_keys
from ledger.services.api_keys import AuthenticatedMerchant
from ledger.services.errors import Unauthenticated

# auto_error=False: FastAPI's own error would be {"detail": ...} without our
# shape; we raise Unauthenticated instead. Declaring the scheme still puts it
# in the OpenAPI docs ("Authorize" button).
_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="MerchantApiKey",
    description="A merchant API key from `python -m ledger.cli create-merchant`.",
)


def authenticate_merchant(
    session: Annotated[Session, Depends(get_session)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AuthenticatedMerchant:
    if credentials is None:  # no header, or not "Bearer <token>"
        raise Unauthenticated(
            "missing API key: send 'Authorization: Bearer <key>'", invalid_token=False
        )
    with session.begin():
        merchant = api_keys.authenticate(session, credentials.credentials)
    if merchant is None:
        # Same answer for unknown, malformed and revoked keys.
        raise Unauthenticated("invalid API key", invalid_token=True)
    return merchant


MerchantDep = Annotated[AuthenticatedMerchant, Depends(authenticate_merchant)]
REQUIRE_MERCHANT = Depends(authenticate_merchant)
