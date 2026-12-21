"""Public routes outside /v1: the landing redirect and the health check.

No auth and no rate limit (they are not on a /v1 router). Both also answer
HEAD, which uptime monitors and link checkers send: FastAPI doesn't add it to
a GET route by itself, so it would be a 405. The HEAD routes stay out of the
OpenAPI schema; the server sends the headers without the body.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ledger.api.schemas import HealthOut
from ledger.db.session import get_session

router = APIRouter(tags=["health"])


@router.get("/", include_in_schema=False)
@router.head("/", include_in_schema=False)
def root() -> RedirectResponse:
    """The bare URL (the README's live-demo link) lands on the guided
    playground, which anyone can use without reading API docs; it links to
    /docs for engineers. 307, not 301: a permanent redirect is cached by
    browsers, and this one already changed once (it pointed at /docs in
    1.0.0). /docs and /openapi.json are FastAPI's defaults, served in every
    environment (read-only, no secrets); tests/unit/test_landing.py checks
    both for a production config."""
    return RedirectResponse("/playground", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/health", response_model=HealthOut)
@router.head("/health", include_in_schema=False)
def health(response: Response, session: Annotated[Session, Depends(get_session)]) -> HealthOut:
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        # 503 lets a load balancer / orchestrator stop routing traffic here.
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthOut(status="unavailable", database="unreachable")
    return HealthOut(status="ok", database="ok")
