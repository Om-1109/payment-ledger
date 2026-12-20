"""The property-test client sends the requests the API expects.

If this helper builds a request wrongly, every property test fails at once
with confusing errors. This is the one place that says "the helper itself works".
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.integration.conftest import create_customer, create_merchant
from tests.integration.payments_client import PaymentsClient


@pytest.fixture
def api(client: TestClient, engine: Engine) -> PaymentsClient:
    return PaymentsClient(client, create_merchant(engine))


@pytest.fixture
def customer(client: TestClient, api: PaymentsClient) -> uuid.UUID:
    return create_customer(client, api.merchant)


def test_full_lifecycle_through_the_client(api: PaymentsClient, customer: uuid.UUID) -> None:
    resp = api.authorize(customer, 10_000)
    assert resp.status_code == 201, resp.text
    pid = uuid.UUID(resp.json()["id"])

    assert api.capture(pid).json()["status"] == "captured"

    partial = api.refund(pid, 3_000).json()
    assert (partial["status"], partial["refunded_paise"]) == ("partially_refunded", 3_000)

    full = api.refund(pid).json()  # no amount = refund the rest
    assert (full["status"], full["refunded_paise"]) == ("refunded", 10_000)

    detail = api.get(pid)
    assert detail.status_code == 200
    assert detail.json()["merchant_id"] == str(api.merchant_id)  # the key's merchant
    assert sum(e["amount_paise"] for e in detail.json()["entries"]) == 0


def test_void_and_invalid_move(api: PaymentsClient, customer: uuid.UUID) -> None:
    pid = uuid.UUID(api.authorize(customer, 500).json()["id"])
    assert api.void(pid).json()["status"] == "voided"

    resp = api.capture(pid)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "invalid_transition"


def test_passing_the_same_key_replays(api: PaymentsClient, customer: uuid.UUID) -> None:
    first = api.authorize(customer, 700, key="same")
    again = api.authorize(customer, 700, key="same")
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.content == first.content
