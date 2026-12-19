import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from ledger.models import Account, EntryKind
from tests.integration.conftest import create_account, insert_payment, post_entries


class TestCreateAccount:
    @pytest.mark.parametrize("owner_type", ["customer", "merchant"])
    def test_creates_and_persists(
        self, client: TestClient, engine: Engine, owner_type: str
    ) -> None:
        resp = client.post("/v1/accounts", json={"owner_type": owner_type})

        assert resp.status_code == 201
        body = resp.json()
        assert body["owner_type"] == owner_type
        assert body["currency"] == "INR"  # default
        assert body["created_at"]
        with engine.connect() as conn:
            row = conn.execute(select(Account).where(Account.id == uuid.UUID(body["id"]))).one()
        assert row.owner_type == owner_type

    @pytest.mark.parametrize(
        "payload",
        [
            {},  # owner_type missing
            {"owner_type": "bank"},  # not an allowed owner type
            {"owner_type": "customer", "currency": "USD"},  # INR only
            {"owner_type": "customer", "balance_paise": 100},  # unknown field
        ],
    )
    def test_rejects_invalid_payload(self, client: TestClient, payload: dict[str, Any]) -> None:
        assert client.post("/v1/accounts", json=payload).status_code == 422


class TestBalance:
    def test_new_account_has_zero_balance(self, client: TestClient) -> None:
        acct = create_account(client)

        resp = client.get(f"/v1/accounts/{acct}/balance")

        assert resp.status_code == 200
        assert resp.json() == {"account_id": str(acct), "currency": "INR", "balance_paise": 0}

    def test_balance_is_sum_of_entries(self, client: TestClient, engine: Engine) -> None:
        customer = create_account(client, "customer")
        merchant = create_account(client, "merchant")
        # Customer pays 1299.99 INR, then gets a 300.00 INR partial refund.
        payment = insert_payment(engine, merchant, customer, 129_999)
        post_entries(engine, payment, [(customer, -129_999), (merchant, 129_999)])
        post_entries(engine, payment, [(merchant, -30_000), (customer, 30_000)], EntryKind.REFUND)

        cust = client.get(f"/v1/accounts/{customer}/balance").json()
        merch = client.get(f"/v1/accounts/{merchant}/balance").json()

        assert cust["balance_paise"] == -99_999
        assert merch["balance_paise"] == 99_999
        assert cust["balance_paise"] + merch["balance_paise"] == 0  # money is conserved

    def test_unknown_account_is_404(self, client: TestClient) -> None:
        resp = client.get(f"/v1/accounts/{uuid.uuid4()}/balance")
        assert resp.status_code == 404
        assert resp.json() == {"error": {"code": "not_found", "message": "account not found"}}

    def test_malformed_id_is_422(self, client: TestClient) -> None:
        assert client.get("/v1/accounts/not-a-uuid/balance").status_code == 422
