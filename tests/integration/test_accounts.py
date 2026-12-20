"""/v1/accounts: a merchant creates customers, and reads only its own balance (D2)."""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from ledger.models import Account, EntryKind
from tests.integration.conftest import (
    Merchant,
    create_customer,
    create_merchant,
    insert_payment,
    post_entries,
)


@pytest.fixture
def merchant(engine: Engine) -> Merchant:
    return create_merchant(engine)


class TestCreateAccount:
    @pytest.mark.parametrize("payload", [{}, {"owner_type": "customer"}, {"currency": "INR"}])
    def test_creates_a_customer_and_persists_it(
        self, client: TestClient, engine: Engine, merchant: Merchant, payload: dict[str, Any]
    ) -> None:
        resp = client.post("/v1/accounts", json=payload, headers=merchant.headers)

        assert resp.status_code == 201
        body = resp.json()
        assert body["owner_type"] == "customer"  # the default, and the only option
        assert body["currency"] == "INR"
        assert body["created_at"]
        with engine.connect() as conn:
            row = conn.execute(select(Account).where(Account.id == uuid.UUID(body["id"]))).one()
        assert row.owner_type == "customer"

    def test_merchants_cannot_be_created_through_the_api(
        self, client: TestClient, merchant: Merchant
    ) -> None:
        """Merchants come only from the admin CLI, with their key (ADR 0004)."""
        resp = client.post(
            "/v1/accounts", json={"owner_type": "merchant"}, headers=merchant.headers
        )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "validation_error"

    @pytest.mark.parametrize(
        "payload",
        [
            {"owner_type": "bank"},  # not an allowed owner type
            {"currency": "USD"},  # INR only
            {"balance_paise": 100},  # unknown field
        ],
    )
    def test_rejects_invalid_payload(
        self, client: TestClient, merchant: Merchant, payload: dict[str, Any]
    ) -> None:
        resp = client.post("/v1/accounts", json=payload, headers=merchant.headers)
        assert resp.status_code == 422

    def test_needs_an_api_key(self, client: TestClient) -> None:
        resp = client.post("/v1/accounts", json={})
        assert resp.status_code == 401
        assert resp.headers["WWW-Authenticate"] == "Bearer"


class TestBalance:
    def test_new_merchant_has_zero_balance(self, client: TestClient, merchant: Merchant) -> None:
        resp = client.get(f"/v1/accounts/{merchant.id}/balance", headers=merchant.headers)

        assert resp.status_code == 200
        assert resp.json() == {
            "account_id": str(merchant.id),
            "currency": "INR",
            "balance_paise": 0,
        }

    def test_balance_is_sum_of_entries(
        self, client: TestClient, engine: Engine, merchant: Merchant
    ) -> None:
        customer = create_customer(client, merchant)
        # Customer pays 1299.99 INR, then gets a 300.00 INR partial refund.
        payment = insert_payment(engine, merchant.id, customer, 129_999)
        post_entries(engine, payment, [(customer, -129_999), (merchant.id, 129_999)])
        post_entries(
            engine, payment, [(merchant.id, -30_000), (customer, 30_000)], EntryKind.REFUND
        )

        resp = client.get(f"/v1/accounts/{merchant.id}/balance", headers=merchant.headers)

        assert resp.json()["balance_paise"] == 99_999

    def test_customer_balances_are_not_readable(
        self, client: TestClient, merchant: Merchant
    ) -> None:
        """Not even by the merchant that created the customer: a customer's balance
        includes its payments to other merchants (D2). 404, not 403: don't confirm
        that the account exists."""
        customer = create_customer(client, merchant)
        resp = client.get(f"/v1/accounts/{customer}/balance", headers=merchant.headers)
        assert resp.status_code == 404
        assert resp.json() == {"error": {"code": "not_found", "message": "account not found"}}

    def test_another_merchants_balance_is_not_found(
        self, client: TestClient, engine: Engine, merchant: Merchant
    ) -> None:
        other = create_merchant(engine)
        resp = client.get(f"/v1/accounts/{other.id}/balance", headers=merchant.headers)
        assert resp.status_code == 404

    def test_unknown_account_is_404(self, client: TestClient, merchant: Merchant) -> None:
        resp = client.get(f"/v1/accounts/{uuid.uuid4()}/balance", headers=merchant.headers)
        assert resp.status_code == 404
        assert resp.json() == {"error": {"code": "not_found", "message": "account not found"}}

    def test_malformed_id_is_422(self, client: TestClient, merchant: Merchant) -> None:
        resp = client.get("/v1/accounts/not-a-uuid/balance", headers=merchant.headers)
        assert resp.status_code == 422
