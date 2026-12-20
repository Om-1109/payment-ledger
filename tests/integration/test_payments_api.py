"""HTTP tests for /v1/payments: every endpoint, happy path and each error.

(Real-concurrency tests against a running server are in step 8.)
"""

import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, func, select, text

from ledger.models import AuditLog, LedgerEntry, Payment
from tests.integration.conftest import Merchant, create_customer, create_merchant

AMOUNT = 50_000


@dataclass(frozen=True)
class Parties:
    merchant: Merchant  # the caller: its API key goes on every request
    customer: uuid.UUID


@pytest.fixture
def parties(client: TestClient, engine: Engine) -> Parties:
    merchant = create_merchant(engine)
    return Parties(merchant, create_customer(client, merchant))


def new_key() -> str:
    return f"key-{uuid.uuid4()}"


def authorize(
    client: TestClient, p: Parties, amount: Any = AMOUNT, key: str | None = None
) -> Response:
    return client.post(
        "/v1/payments",
        json={"customer_id": str(p.customer), "amount_paise": amount},
        headers={**p.merchant.headers, "Idempotency-Key": key or new_key()},
    )


def authorized_id(client: TestClient, p: Parties) -> str:
    resp = authorize(client, p)
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def action(
    client: TestClient,
    pid: str,
    name: str,
    merchant: Merchant,
    key: str | None = None,
    **extra: Any,
) -> Response:
    return client.post(
        f"/v1/payments/{pid}/{name}",
        json=extra,
        headers={**merchant.headers, "Idempotency-Key": key or new_key()},
    )


def get(client: TestClient, pid: str, merchant: Merchant) -> Response:
    return client.get(f"/v1/payments/{pid}", headers=merchant.headers)


def error_code(resp: Response) -> str:
    return str(resp.json()["error"]["code"])


def count(
    engine: Engine, model: type[Payment] | type[AuditLog] | type[LedgerEntry], **where: Any
) -> int:
    with engine.connect() as conn:
        stmt = select(func.count()).select_from(model)
        for col, val in where.items():
            stmt = stmt.where(getattr(model, col) == val)
        return int(conn.scalar(stmt) or 0)


# ============================================================== authorize


class TestAuthorize:
    def test_creates_authorized_payment(self, client: TestClient, parties: Parties) -> None:
        resp = authorize(client, parties)

        assert resp.status_code == 201
        assert resp.headers["Idempotent-Replayed"] == "false"
        body = resp.json()
        assert body["status"] == "authorized"
        assert body["amount_paise"] == AMOUNT
        assert body["refunded_paise"] == 0
        assert body["merchant_id"] == str(parties.merchant.id)  # from the key
        assert body["customer_id"] == str(parties.customer)
        assert set(body) == {
            "id", "merchant_id", "customer_id", "amount_paise", "refunded_paise",
            "status", "created_at", "updated_at",
        }  # fmt: skip

    def test_retry_replays_byte_for_byte(
        self, client: TestClient, engine: Engine, parties: Parties
    ) -> None:
        key = new_key()
        first = authorize(client, parties, key=key)
        retry = authorize(client, parties, key=key)

        assert retry.status_code == 201
        assert retry.headers["Idempotent-Replayed"] == "true"
        assert retry.content == first.content  # identical bytes, not just equal JSON
        assert count(engine, Payment, customer_id=parties.customer) == 1
        assert count(engine, AuditLog, payment_id=uuid.UUID(first.json()["id"])) == 1

    def test_same_key_different_body_is_422(self, client: TestClient, parties: Parties) -> None:
        key = new_key()
        authorize(client, parties, key=key)
        resp = authorize(client, parties, amount=AMOUNT + 1, key=key)
        assert resp.status_code == 422
        assert error_code(resp) == "idempotency_key_reused"

    def test_same_key_on_another_endpoint_is_422(
        self, client: TestClient, parties: Parties
    ) -> None:
        key = new_key()
        pid = authorize(client, parties, key=key).json()["id"]
        resp = action(client, pid, "void", parties.merchant, key=key)
        assert resp.status_code == 422
        assert error_code(resp) == "idempotency_key_reused"

    def test_same_key_two_merchants_are_independent(
        self, client: TestClient, engine: Engine, parties: Parties
    ) -> None:
        other = Parties(create_merchant(engine), parties.customer)
        key = new_key()
        a = authorize(client, parties, key=key)
        b = authorize(client, other, key=key)
        assert (a.status_code, b.status_code) == (201, 201)
        assert a.json()["id"] != b.json()["id"]

    @pytest.mark.parametrize(
        "amount",
        [100.0, 100.5, "100", True, 0, -1, None, 2**63],
        ids=["float-whole", "float", "string", "bool", "zero", "negative", "null", "too-big"],
    )
    def test_rejects_bad_amounts(self, client: TestClient, parties: Parties, amount: Any) -> None:
        resp = authorize(client, parties, amount=amount)
        assert resp.status_code == 422
        assert error_code(resp) == "validation_error"

    def test_accepts_bigint_max(self, client: TestClient, parties: Parties) -> None:
        assert authorize(client, parties, amount=2**63 - 1).status_code == 201

    @pytest.mark.parametrize(
        "payload",
        [
            {"customer_id": "x", "amount_paise": 1},
            {"amount_paise": 1},  # customer_id missing
        ],
    )
    def test_rejects_bad_payloads(
        self, client: TestClient, parties: Parties, payload: dict[str, Any]
    ) -> None:
        resp = client.post(
            "/v1/payments",
            json=payload,
            headers={**parties.merchant.headers, "Idempotency-Key": new_key()},
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize("named", ["self", "other", "garbage"])
    def test_merchant_id_in_the_body_is_rejected(
        self, client: TestClient, engine: Engine, parties: Parties, named: str
    ) -> None:
        """The merchant is whoever owns the key. Naming one in the body, even
        yourself, is a 422 (extra="forbid"), so nobody can try to act as another."""
        merchant_id = {
            "self": str(parties.merchant.id),
            "other": str(create_merchant(engine).id),
            "garbage": "not-a-uuid",
        }[named]
        resp = client.post(
            "/v1/payments",
            json={
                "merchant_id": merchant_id,
                "customer_id": str(parties.customer),
                "amount_paise": 1,
            },
            headers={**parties.merchant.headers, "Idempotency-Key": new_key()},
        )
        assert resp.status_code == 422
        assert error_code(resp) == "validation_error"

    def test_rejects_unknown_fields(self, client: TestClient, parties: Parties) -> None:
        resp = client.post(
            "/v1/payments",
            json={
                "customer_id": str(parties.customer),
                "amount_paise": 1,
                "status": "captured",
            },
            headers={**parties.merchant.headers, "Idempotency-Key": new_key()},
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize(
        "headers", [{}, {"Idempotency-Key": ""}, {"Idempotency-Key": "x" * 256}]
    )
    def test_requires_a_valid_idempotency_key(
        self, client: TestClient, parties: Parties, headers: dict[str, str]
    ) -> None:
        resp = client.post(
            "/v1/payments",
            json={"customer_id": str(parties.customer), "amount_paise": 1},
            headers={**parties.merchant.headers, **headers},
        )
        assert resp.status_code == 422
        assert error_code(resp) == "validation_error"

    def test_unknown_customer_is_422_and_the_answer_is_stored(
        self, client: TestClient, parties: Parties
    ) -> None:
        bad = Parties(parties.merchant, uuid.uuid4())
        key = new_key()
        first = authorize(client, bad, key=key)
        retry = authorize(client, bad, key=key)

        assert first.status_code == 422
        assert error_code(first) == "invalid_account"
        assert retry.headers["Idempotent-Replayed"] == "true"
        assert retry.content == first.content

    def test_a_merchant_account_cannot_be_the_customer(
        self, client: TestClient, parties: Parties
    ) -> None:
        """Paying yourself: customer_id names the caller's own merchant account."""
        resp = authorize(client, Parties(parties.merchant, parties.merchant.id))
        assert resp.status_code == 422
        assert error_code(resp) == "invalid_account"


# ============================================================== capture / void


class TestCapture:
    def test_captures_and_posts_entries(
        self, client: TestClient, engine: Engine, parties: Parties
    ) -> None:
        pid = authorized_id(client, parties)
        resp = action(client, pid, "capture", parties.merchant)

        assert resp.status_code == 200
        assert resp.json()["status"] == "captured"
        assert count(engine, LedgerEntry, payment_id=uuid.UUID(pid)) == 2

    def test_retry_with_same_key_replays(
        self, client: TestClient, engine: Engine, parties: Parties
    ) -> None:
        pid = authorized_id(client, parties)
        key = new_key()
        first = action(client, pid, "capture", parties.merchant, key=key)
        retry = action(client, pid, "capture", parties.merchant, key=key)

        assert (first.status_code, retry.status_code) == (200, 200)
        assert retry.headers["Idempotent-Replayed"] == "true"
        assert retry.content == first.content
        assert count(engine, LedgerEntry, payment_id=uuid.UUID(pid)) == 2  # not 4

    def test_second_capture_with_new_key_is_409(
        self, client: TestClient, engine: Engine, parties: Parties
    ) -> None:
        pid = authorized_id(client, parties)
        action(client, pid, "capture", parties.merchant)
        resp = action(client, pid, "capture", parties.merchant)

        assert resp.status_code == 409
        assert resp.json() == {
            "error": {
                "code": "invalid_transition",
                "message": "cannot capture a payment that is captured",
            }
        }
        assert count(engine, LedgerEntry, payment_id=uuid.UUID(pid)) == 2

    def test_capture_voided_is_409_and_retry_replays_it(
        self, client: TestClient, parties: Parties
    ) -> None:
        pid = authorized_id(client, parties)
        action(client, pid, "void", parties.merchant)
        key = new_key()
        first = action(client, pid, "capture", parties.merchant, key=key)
        retry = action(client, pid, "capture", parties.merchant, key=key)

        assert first.status_code == retry.status_code == 409
        assert retry.headers["Idempotent-Replayed"] == "true"
        assert retry.content == first.content


class TestVoid:
    def test_voids_without_entries(
        self, client: TestClient, engine: Engine, parties: Parties
    ) -> None:
        pid = authorized_id(client, parties)
        resp = action(client, pid, "void", parties.merchant)

        assert resp.status_code == 200
        assert resp.json()["status"] == "voided"
        assert count(engine, LedgerEntry, payment_id=uuid.UUID(pid)) == 0

    def test_void_captured_is_409(self, client: TestClient, parties: Parties) -> None:
        pid = authorized_id(client, parties)
        action(client, pid, "capture", parties.merchant)
        resp = action(client, pid, "void", parties.merchant)
        assert resp.status_code == 409
        assert error_code(resp) == "invalid_transition"


# ============================================================== refund


class TestRefund:
    @pytest.fixture
    def captured(self, client: TestClient, parties: Parties) -> str:
        pid = authorized_id(client, parties)
        assert action(client, pid, "capture", parties.merchant).status_code == 200
        return pid

    def test_partial_then_rest(self, client: TestClient, parties: Parties, captured: str) -> None:
        r1 = action(client, captured, "refund", parties.merchant, amount_paise=20_000)
        assert r1.status_code == 200
        assert (r1.json()["status"], r1.json()["refunded_paise"]) == ("partially_refunded", 20_000)

        r2 = action(client, captured, "refund", parties.merchant)  # no amount = the rest
        assert (r2.json()["status"], r2.json()["refunded_paise"]) == ("refunded", AMOUNT)

        # Fully refunded: the merchant is back to 0. (Customer balances aren't
        # readable through the API: D2.)
        m = parties.merchant
        bal = client.get(f"/v1/accounts/{m.id}/balance", headers=m.headers).json()
        assert bal["balance_paise"] == 0

    def test_explicit_null_amount_means_the_rest(
        self, client: TestClient, parties: Parties, captured: str
    ) -> None:
        resp = action(client, captured, "refund", parties.merchant, amount_paise=None)
        assert resp.json()["status"] == "refunded"

    def test_over_refund_is_422(self, client: TestClient, parties: Parties, captured: str) -> None:
        action(client, captured, "refund", parties.merchant, amount_paise=30_000)
        resp = action(client, captured, "refund", parties.merchant, amount_paise=20_001)

        assert resp.status_code == 422
        assert resp.json() == {
            "error": {
                "code": "refund_exceeds_available",
                "message": "refund of 20001 paise exceeds the 20000 paise still refundable",
            }
        }

    def test_retried_partial_refund_refunds_once(
        self, client: TestClient, engine: Engine, parties: Parties, captured: str
    ) -> None:
        key = new_key()
        for _ in range(3):
            resp = action(client, captured, "refund", parties.merchant, key=key, amount_paise=1_000)
            assert resp.status_code == 200
        assert resp.json()["refunded_paise"] == 1_000
        assert count(engine, LedgerEntry, payment_id=uuid.UUID(captured)) == 4  # capture + 1 refund

    @pytest.mark.parametrize("amount", [0, -5, 10.0, "10", True])
    def test_rejects_bad_amounts(
        self, client: TestClient, parties: Parties, captured: str, amount: Any
    ) -> None:
        resp = action(client, captured, "refund", parties.merchant, amount_paise=amount)
        assert resp.status_code == 422
        assert error_code(resp) == "validation_error"

    def test_refund_authorized_is_409(self, client: TestClient, parties: Parties) -> None:
        pid = authorized_id(client, parties)
        resp = action(client, pid, "refund", parties.merchant)
        assert resp.status_code == 409
        assert error_code(resp) == "invalid_transition"

    def test_refund_fully_refunded_is_409(
        self, client: TestClient, parties: Parties, captured: str
    ) -> None:
        action(client, captured, "refund", parties.merchant)
        resp = action(client, captured, "refund", parties.merchant, amount_paise=1)
        assert resp.status_code == 409


# ============================================================== get + scoping


class TestGet:
    def test_returns_payment_and_entries(self, client: TestClient, parties: Parties) -> None:
        pid = authorized_id(client, parties)
        action(client, pid, "capture", parties.merchant)
        action(client, pid, "refund", parties.merchant, amount_paise=5_000)

        resp = get(client, pid, parties.merchant)
        assert resp.status_code == 200
        body = resp.json()
        assert (body["status"], body["refunded_paise"]) == ("partially_refunded", 5_000)
        legs = sorted((e["kind"], e["account_id"], e["amount_paise"]) for e in body["entries"])
        m, c = str(parties.merchant.id), str(parties.customer)
        assert legs == sorted(
            [
                ("capture", c, -AMOUNT),
                ("capture", m, AMOUNT),
                ("refund", m, -5_000),
                ("refund", c, 5_000),
            ]
        )
        assert sum(e["amount_paise"] for e in body["entries"]) == 0

    def test_authorized_payment_has_no_entries(self, client: TestClient, parties: Parties) -> None:
        pid = authorized_id(client, parties)
        assert get(client, pid, parties.merchant).json()["entries"] == []

    def test_merchant_id_in_the_query_is_ignored(
        self, client: TestClient, engine: Engine, parties: Parties
    ) -> None:
        """Another merchant's key + ?merchant_id=<the owner> still gets 404:
        only the key decides who is asking."""
        pid = authorized_id(client, parties)
        other = create_merchant(engine)
        resp = client.get(
            f"/v1/payments/{pid}",
            params={"merchant_id": str(parties.merchant.id)},
            headers=other.headers,
        )
        assert resp.status_code == 404


class TestNotFound:
    @pytest.mark.parametrize("op", ["capture", "void", "refund", "get"])
    def test_other_merchants_payment_is_404(
        self, client: TestClient, engine: Engine, parties: Parties, op: str
    ) -> None:
        pid = authorized_id(client, parties)
        other = create_merchant(engine)
        resp = get(client, pid, other) if op == "get" else action(client, pid, op, other)
        assert resp.status_code == 404
        assert resp.json() == {"error": {"code": "not_found", "message": "payment not found"}}

    @pytest.mark.parametrize("op", ["capture", "void", "refund", "get"])
    def test_unknown_payment_is_404(self, client: TestClient, parties: Parties, op: str) -> None:
        pid = str(uuid.uuid4())
        resp = (
            get(client, pid, parties.merchant)
            if op == "get"
            else action(client, pid, op, parties.merchant)
        )
        assert resp.status_code == 404

    def test_malformed_payment_id_is_422(self, client: TestClient, parties: Parties) -> None:
        resp = action(client, "not-a-uuid", "capture", parties.merchant)
        assert resp.status_code == 422


# ============================================================== audit


def test_every_write_audits_once_and_replays_audit_nothing(
    client: TestClient, engine: Engine, parties: Parties
) -> None:
    pid = authorized_id(client, parties)
    capture_key, refund_key = new_key(), new_key()
    for _ in range(2):  # second round = replays
        action(client, pid, "capture", parties.merchant, key=capture_key)
        action(client, pid, "refund", parties.merchant, key=refund_key, amount_paise=1)
    action(client, pid, "void", parties.merchant)  # 409: no status change, no audit row

    with engine.connect() as conn:
        rows = conn.execute(
            select(AuditLog.from_status, AuditLog.to_status, AuditLog.actor)
            .where(AuditLog.payment_id == uuid.UUID(pid))
            .order_by(AuditLog.at, AuditLog.id)
        ).all()
    actor = parties.merchant.actor  # api_key:<key_id>: which key did it
    assert [tuple(r) for r in rows] == [
        (None, "authorized", actor),
        ("authorized", "captured", actor),
        ("captured", "partially_refunded", actor),
    ]


def test_get_isolation_level_does_not_leak_to_the_pool(
    client: TestClient, parties: Parties
) -> None:
    """GET uses REPEATABLE READ; the pooled connection must go back to READ
    COMMITTED, or later writes would hit serialization failures under load.
    (Sequential requests on a fresh app reuse a single pooled connection.)"""
    pid = authorized_id(client, parties)
    assert get(client, pid, parties.merchant).status_code == 200

    factory = client.app.state.session_factory  # type: ignore[attr-defined]
    assert factory.kw["bind"].pool.checkedin() == 1  # exactly the one GET used
    with factory() as session:
        assert session.scalar(text("SHOW transaction_isolation")) == "read committed"
