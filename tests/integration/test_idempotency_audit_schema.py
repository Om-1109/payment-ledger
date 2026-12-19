"""Migration 0004: idempotency_keys and audit_log rules, enforced by Postgres."""

import hashlib
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, insert, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from ledger.models import AuditLog, IdempotencyKey
from ledger.services.state_machine import PaymentStatus
from tests.integration.conftest import create_account, insert_payment, post_entries

CHECK_VIOLATION = "23514"
RESTRICT_VIOLATION = "23001"
UNIQUE_VIOLATION = "23505"

HASH = hashlib.sha256(b"POST /v1/payments {}").hexdigest()
RESPONSE: dict[str, Any] = {"id": "x", "status": "authorized"}


def diag(exc: DBAPIError) -> tuple[str | None, str | None]:
    sqlstate = getattr(exc.orig, "sqlstate", None)
    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    return sqlstate, constraint


def claim(conn: Connection, merchant: uuid.UUID, key: str, **extra: Any) -> uuid.UUID:
    row_id: uuid.UUID = conn.execute(
        insert(IdempotencyKey)
        .values(merchant_id=merchant, key=key, request_hash=HASH, **extra)
        .returning(IdempotencyKey.id)
    ).scalar_one()
    return row_id


def store(conn: Connection, row_id: uuid.UUID) -> None:
    conn.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.id == row_id)
        .values(response_body=RESPONSE, status_code=201)
    )


@pytest.fixture
def merchant(client: TestClient) -> uuid.UUID:
    return create_account(client, "merchant")


class TestIdempotencyKeys:
    def test_claim_then_store_in_one_transaction_commits(
        self, engine: Engine, merchant: uuid.UUID
    ) -> None:
        with engine.begin() as conn:
            row_id = claim(conn, merchant, "k1")
            store(conn, row_id)

        with engine.connect() as conn:
            row = conn.execute(select(IdempotencyKey).where(IdempotencyKey.id == row_id)).one()
        assert (row.status_code, row.response_body) == (201, RESPONSE)  # JSONB round-trips

    def test_commit_without_response_is_rejected(self, engine: Engine, merchant: uuid.UUID) -> None:
        with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
            claim(conn, merchant, "k-no-response")
        assert diag(exc_info.value) == (CHECK_VIOLATION, "idempotency_keys_response_stored")
        # ...and the key is free again: nothing was saved.
        with engine.begin() as conn:
            store(conn, claim(conn, merchant, "k-no-response"))

    def test_stored_response_is_write_once(self, engine: Engine, merchant: uuid.UUID) -> None:
        with engine.begin() as conn:
            row_id = claim(conn, merchant, "k-once")
            store(conn, row_id)

        with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
            conn.execute(
                update(IdempotencyKey)
                .where(IdempotencyKey.id == row_id)
                .values(response_body={"tampered": True}, status_code=200)
            )
        assert diag(exc_info.value)[0] == RESTRICT_VIOLATION

    def test_same_key_same_merchant_is_unique(self, engine: Engine, merchant: uuid.UUID) -> None:
        with engine.begin() as conn:
            store(conn, claim(conn, merchant, "dup"))

        with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
            claim(conn, merchant, "dup")
        assert diag(exc_info.value) == (UNIQUE_VIOLATION, "uq_idempotency_keys_merchant_id")

    def test_same_key_different_merchants_is_fine(self, engine: Engine, client: TestClient) -> None:
        m1, m2 = create_account(client, "merchant"), create_account(client, "merchant")
        with engine.begin() as conn:
            store(conn, claim(conn, m1, "shared"))
            store(conn, claim(conn, m2, "shared"))

    def test_concurrent_claim_waits_then_fails(self, engine: Engine, merchant: uuid.UUID) -> None:
        """The core of ADR 0002: a second INSERT of an uncommitted key blocks.

        With a lock_timeout it gives up with 55P03 instead of waiting forever;
        the service will turn that into 409 "still in progress".
        """
        with engine.connect() as first, engine.connect() as second:
            row_id = claim(first, merchant, "in-flight")  # not committed yet

            second.execute(text("SET LOCAL lock_timeout = '200ms'"))
            with pytest.raises(DBAPIError) as exc_info:
                claim(second, merchant, "in-flight")
            assert diag(exc_info.value)[0] == "55P03"  # lock_not_available
            second.rollback()

            store(first, row_id)
            first.commit()

    @pytest.mark.parametrize(
        ("values", "constraint"),
        [
            ({"key": ""}, "ck_idempotency_keys_key_length"),
            ({"request_hash": "not-a-hash"}, "ck_idempotency_keys_request_hash_sha256_hex"),
            ({"request_hash": HASH.upper()}, "ck_idempotency_keys_request_hash_sha256_hex"),
            (
                {"response_body": RESPONSE, "status_code": 99},
                "ck_idempotency_keys_status_code_http",
            ),
            ({"response_body": RESPONSE}, "ck_idempotency_keys_response_complete"),
            ({"status_code": 201}, "ck_idempotency_keys_response_complete"),
        ],
    )
    def test_bad_rows_are_rejected(
        self, engine: Engine, merchant: uuid.UUID, values: dict[str, Any], constraint: str
    ) -> None:
        row: dict[str, Any] = {
            "merchant_id": merchant,
            "key": f"k-{uuid.uuid4()}",
            "request_hash": HASH,
        } | values
        with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
            conn.execute(insert(IdempotencyKey).values(**row))
        assert diag(exc_info.value) == (CHECK_VIOLATION, constraint)


class TestAuditLog:
    @pytest.fixture
    def payment(self, engine: Engine, client: TestClient, merchant: uuid.UUID) -> uuid.UUID:
        return insert_payment(
            engine, merchant, create_account(client), status=PaymentStatus.AUTHORIZED
        )

    def test_first_row_has_no_from_status(self, engine: Engine, payment: uuid.UUID) -> None:
        with engine.begin() as conn:
            conn.execute(
                insert(AuditLog).values(
                    payment_id=payment, from_status=None, to_status="authorized", actor="m"
                )
            )
            row = conn.execute(select(AuditLog).where(AuditLog.payment_id == payment)).one()
        assert row.from_status is None
        assert row.at is not None

    @pytest.mark.parametrize(
        ("values", "constraint"),
        [
            ({"to_status": "pending"}, "ck_audit_log_to_status"),
            ({"from_status": "pending"}, "ck_audit_log_from_status"),
        ],
    )
    def test_statuses_are_checked(
        self, engine: Engine, payment: uuid.UUID, values: dict[str, Any], constraint: str
    ) -> None:
        row = {"payment_id": payment, "to_status": "captured", "actor": "m"} | values
        with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
            conn.execute(insert(AuditLog).values(**row))
        assert diag(exc_info.value) == (CHECK_VIOLATION, constraint)

    def test_needs_existing_payment(self, engine: Engine) -> None:
        with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
            conn.execute(
                insert(AuditLog).values(payment_id=uuid.uuid4(), to_status="captured", actor="m")
            )
        assert diag(exc_info.value) == ("23503", "fk_audit_log_payment_id_payments")

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE audit_log SET actor = 'someone-else' WHERE payment_id = :pid",
            "DELETE FROM audit_log WHERE payment_id = :pid",
            "TRUNCATE audit_log",
        ],
    )
    def test_is_append_only(self, engine: Engine, payment: uuid.UUID, statement: str) -> None:
        with engine.begin() as conn:
            conn.execute(
                insert(AuditLog).values(payment_id=payment, to_status="authorized", actor="m")
            )

        with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
            conn.execute(text(statement), {"pid": payment})
        assert diag(exc_info.value)[0] == RESTRICT_VIOLATION
        assert "audit_log is append-only" in str(exc_info.value)


def test_ledger_message_still_names_its_table(
    engine: Engine, client: TestClient, merchant: uuid.UUID
) -> None:
    """0004 generalised the 0002 function; the ledger must still be protected."""
    customer = create_account(client)
    pid = insert_payment(engine, merchant, customer, 100)
    post_entries(engine, pid, [(customer, -100), (merchant, 100)])

    with pytest.raises(IntegrityError) as exc_info, engine.begin() as conn:
        conn.execute(text("DELETE FROM ledger_entries WHERE payment_id = :pid"), {"pid": pid})
    assert diag(exc_info.value)[0] == RESTRICT_VIOLATION
    assert "ledger_entries is append-only: DELETE" in str(exc_info.value)
