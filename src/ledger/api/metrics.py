"""``GET /metrics``: Prometheus text format (Week 4 step 1, D1, ADR 0006).

- **No merchant auth, no rate limit:** the scraper is not a merchant, and a
  scrape must never be throttled or spend a merchant's tokens. Like
  ``/health``, it is outside the ``/v1`` routers.
- **Optional bearer token:** if ``METRICS_TOKEN`` is set (the public deploy),
  the scraper must send ``Authorization: Bearer <token>``; otherwise 401. If
  unset (local dev), it is open. Compared in constant time.
- Not in the OpenAPI docs: it is for operators, not API clients.
"""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from ledger.config import Settings
from ledger.metrics import METRICS_PATH, Metrics
from ledger.services.errors import Unauthenticated

router = APIRouter()

_bearer = HTTPBearer(auto_error=False)


def _check_token(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    settings: Settings = request.app.state.settings
    if settings.metrics_token is None:
        return
    if credentials is None:
        raise Unauthenticated("missing metrics token", invalid_token=False)
    expected = settings.metrics_token.get_secret_value().encode()
    if not hmac.compare_digest(credentials.credentials.encode(), expected):
        raise Unauthenticated("invalid metrics token", invalid_token=True)


@router.get(METRICS_PATH, include_in_schema=False, dependencies=[Depends(_check_token)])
def metrics(request: Request) -> Response:
    registry: Metrics = request.app.state.metrics
    return Response(generate_latest(registry.registry), media_type=CONTENT_TYPE_LATEST)
