"""Liveness + database connectivity check."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ledger.api.schemas import HealthOut
from ledger.db.session import get_session

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthOut)
def health(response: Response, session: Annotated[Session, Depends(get_session)]) -> HealthOut:
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        # 503 lets a load balancer / orchestrator stop routing traffic here.
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthOut(status="unavailable", database="unreachable")
    return HealthOut(status="ok", database="ok")
