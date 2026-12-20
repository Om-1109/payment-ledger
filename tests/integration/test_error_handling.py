"""Error handling end to end, with real Postgres errors.

Payment endpoints don't exist yet, so these tests mount tiny test-only routes
on the real app. The key one proves the "failed commit -> 2xx" gap is closed:
a COMMIT rejected by the deferred trigger yields a clean JSON 500, and nothing
is saved.
"""

import uuid
from collections.abc import Iterator
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from ledger.config import Settings
from ledger.db.session import get_session
from ledger.main import create_app
from ledger.models import EntryKind, LedgerEntry
from ledger.services.state_machine import PaymentAction, PaymentStatus, transition
from tests.integration.conftest import insert_account, insert_payment

SessionDep = Annotated[Session, Depends(get_session)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    n: int


def _add_test_routes(app: FastAPI) -> None:
    @app.post("/_test/unbalanced/{payment_id}/{account_id}", status_code=201)
    def unbalanced(
        payment_id: uuid.UUID, account_id: uuid.UUID, session: SessionDep
    ) -> dict[str, str]:
        with session.begin():  # COMMIT happens here, inside the handler
            session.add(
                LedgerEntry(
                    payment_id=payment_id,
                    account_id=account_id,
                    amount_paise=100,
                    kind=EntryKind.CAPTURE,
                )
            )
        return {"status": "created"}  # must never be reached

    @app.post("/_test/invalid-transition")
    def invalid_transition() -> None:
        transition(PaymentStatus.VOIDED, PaymentAction.CAPTURE)

    @app.post("/_test/validate")
    def validate(body: _Body) -> _Body:
        return body


@pytest.fixture
def test_client(database_url: str) -> Iterator[TestClient]:
    app = create_app(Settings(database_url=database_url, rate_limit_enabled=False))
    _add_test_routes(app)
    with TestClient(app) as c:
        yield c


def test_failed_commit_returns_clean_500_and_saves_nothing(
    test_client: TestClient, engine: Engine
) -> None:
    account = insert_account(engine)
    payment_id = insert_payment(engine, insert_account(engine, "merchant"), account)

    resp = test_client.post(f"/_test/unbalanced/{payment_id}/{account}")

    assert resp.status_code == 500
    assert resp.json() == {
        "error": {"code": "ledger_invariant_violated", "message": "ledger entries did not balance"}
    }
    with engine.connect() as conn:
        count = conn.scalar(
            select(func.count())
            .select_from(LedgerEntry)
            .where(LedgerEntry.payment_id == payment_id)
        )
    assert count == 0


def test_domain_error_becomes_409(test_client: TestClient) -> None:
    resp = test_client.post("/_test/invalid-transition")
    assert resp.status_code == 409
    assert resp.json() == {
        "error": {
            "code": "invalid_transition",
            "message": "cannot capture a payment that is voided",
        }
    }


def test_validation_error_uses_same_shape(test_client: TestClient) -> None:
    resp = test_client.post("/_test/validate", json={"n": "abc", "extra": 1})
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "validation_error"
    assert {d["type"] for d in err["details"]} == {"int_parsing", "extra_forbidden"}
    assert all("input" not in d for d in err["details"])  # request data is not echoed


def test_unknown_route_uses_same_shape(test_client: TestClient) -> None:
    resp = test_client.get("/nope")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"
