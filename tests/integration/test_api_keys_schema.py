"""Migration 0005: api_keys rules, enforced by Postgres.

These go around the service on purpose (raw INSERT/UPDATE) to prove that the
database itself refuses bad rows, whatever code path writes them.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, insert, select, text, update
from sqlalchemy.exc import DBAPIError

from ledger.models import ApiKey
from ledger.services.api_keys import generate_key
from tests.integration.conftest import create_account

CHECK_VIOLATION = "23514"
FK_VIOLATION = "23503"
RESTRICT_VIOLATION = "23001"
UNIQUE_VIOLATION = "23505"
STRING_TOO_LONG = "22001"


def diag(exc: DBAPIError) -> tuple[str | None, str | None]:
    sqlstate = getattr(exc.orig, "sqlstate", None)
    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    return sqlstate, constraint


@pytest.fixture
def merchant(client: TestClient) -> uuid.UUID:
    return create_account(client, "merchant")


def add_key(engine: Engine, merchant: uuid.UUID, **override: Any) -> uuid.UUID:
    new = generate_key()
    values: dict[str, Any] = {
        "merchant_id": merchant,
        "prefix": new.prefix,
        "key_hash": new.key_hash,
        **override,
    }
    with engine.begin() as conn:
        key_id: uuid.UUID = conn.execute(
            insert(ApiKey).values(**values).returning(ApiKey.id)
        ).scalar_one()
    return key_id


def rejected(engine: Engine, stmt: Any) -> tuple[str | None, str | None]:
    with pytest.raises(DBAPIError) as exc_info, engine.begin() as conn:
        conn.execute(stmt)
    return diag(exc_info.value)


class TestConstraints:
    def test_valid_key_is_stored_active(self, engine: Engine, merchant: uuid.UUID) -> None:
        key_id = add_key(engine, merchant)
        with engine.connect() as conn:
            row = conn.execute(select(ApiKey.__table__).where(ApiKey.id == key_id)).one()
        assert row.revoked_at is None
        assert row.created_at is not None

    def test_key_hash_is_unique(self, engine: Engine, merchant: uuid.UUID) -> None:
        new = generate_key()
        add_key(engine, merchant, prefix=new.prefix, key_hash=new.key_hash)
        with pytest.raises(DBAPIError) as exc_info:
            add_key(engine, merchant, prefix=new.prefix, key_hash=new.key_hash)
        assert diag(exc_info.value) == (UNIQUE_VIOLATION, "uq_api_keys_key_hash")

    @pytest.mark.parametrize(
        "bad_hash",
        ["", "abc", "A" * 64, "g" * 64, "0" * 63],
        ids=["empty", "short", "uppercase", "not-hex", "63"],
    )
    def test_key_hash_must_be_sha256_hex(
        self, engine: Engine, merchant: uuid.UUID, bad_hash: str
    ) -> None:
        with pytest.raises(DBAPIError) as exc_info:
            add_key(engine, merchant, key_hash=bad_hash)
        assert diag(exc_info.value) == (CHECK_VIOLATION, "ck_api_keys_key_hash_sha256_hex")

    def test_too_long_hash_is_stopped_by_the_column_type(
        self, engine: Engine, merchant: uuid.UUID
    ) -> None:
        """VARCHAR(64) rejects it before the CHECK runs: a different SQLSTATE, same result."""
        with pytest.raises(DBAPIError) as exc_info:
            add_key(engine, merchant, key_hash="0" * 65)
        assert diag(exc_info.value)[0] == STRING_TOO_LONG

    @pytest.mark.parametrize(
        "bad_prefix",
        ["", "sk_", "sk_1234567", "sk_123456789", "pk_12345678", "sk_1234567!"],
        ids=["empty", "bare", "7-chars", "9-chars", "wrong-prefix", "bad-char"],
    )
    def test_prefix_format(self, engine: Engine, merchant: uuid.UUID, bad_prefix: str) -> None:
        with pytest.raises(DBAPIError) as exc_info:
            add_key(engine, merchant, prefix=bad_prefix)
        assert diag(exc_info.value) == (CHECK_VIOLATION, "ck_api_keys_prefix_format")

    def test_cannot_be_revoked_before_it_was_created(
        self, engine: Engine, merchant: uuid.UUID
    ) -> None:
        now = datetime.now(UTC)
        with pytest.raises(DBAPIError) as exc_info:
            add_key(engine, merchant, created_at=now, revoked_at=now - timedelta(seconds=1))
        assert diag(exc_info.value) == (CHECK_VIOLATION, "ck_api_keys_revoked_after_created")

    def test_merchant_must_exist(self, engine: Engine) -> None:
        with pytest.raises(DBAPIError) as exc_info:
            add_key(engine, uuid.uuid4())
        assert diag(exc_info.value) == (FK_VIOLATION, "fk_api_keys_merchant_id_accounts")


class TestRevokeOnlyOnce:
    """Trigger api_keys_revoke_only: the one allowed change is NULL -> revoked_at."""

    def revoke(self, engine: Engine, key_id: uuid.UUID) -> None:
        with engine.begin() as conn:
            conn.execute(update(ApiKey).where(ApiKey.id == key_id).values(revoked_at=text("now()")))

    def test_revoking_an_active_key_is_allowed(self, engine: Engine, merchant: uuid.UUID) -> None:
        key_id = add_key(engine, merchant)
        self.revoke(engine, key_id)
        with engine.connect() as conn:
            assert conn.scalar(select(ApiKey.revoked_at).where(ApiKey.id == key_id)) is not None

    def test_revoking_twice_is_rejected(self, engine: Engine, merchant: uuid.UUID) -> None:
        key_id = add_key(engine, merchant)
        self.revoke(engine, key_id)
        stmt = update(ApiKey).where(ApiKey.id == key_id).values(revoked_at=text("now()"))
        assert rejected(engine, stmt)[0] == RESTRICT_VIOLATION

    def test_unrevoking_is_rejected(self, engine: Engine, merchant: uuid.UUID) -> None:
        key_id = add_key(engine, merchant)
        self.revoke(engine, key_id)
        stmt = update(ApiKey).where(ApiKey.id == key_id).values(revoked_at=None)
        assert rejected(engine, stmt)[0] == RESTRICT_VIOLATION

    @pytest.mark.parametrize("column", ["key_hash", "prefix", "merchant_id"])
    def test_other_columns_are_frozen(
        self, engine: Engine, client: TestClient, merchant: uuid.UUID, column: str
    ) -> None:
        key_id = add_key(engine, merchant)
        other = generate_key()
        new_value: Any = {
            "key_hash": other.key_hash,
            "prefix": other.prefix,
            "merchant_id": create_account(client, "merchant"),
        }[column]
        stmt = update(ApiKey).where(ApiKey.id == key_id).values({column: new_value})
        assert rejected(engine, stmt)[0] == RESTRICT_VIOLATION

    def test_revoking_while_changing_the_hash_is_rejected(
        self, engine: Engine, merchant: uuid.UUID
    ) -> None:
        """Smuggling a change in with a revoke doesn't work either."""
        key_id = add_key(engine, merchant)
        stmt = (
            update(ApiKey)
            .where(ApiKey.id == key_id)
            .values(revoked_at=text("now()"), key_hash=generate_key().key_hash)
        )
        assert rejected(engine, stmt)[0] == RESTRICT_VIOLATION

    def test_delete_is_rejected(self, engine: Engine, merchant: uuid.UUID) -> None:
        key_id = add_key(engine, merchant)
        assert rejected(engine, delete(ApiKey).where(ApiKey.id == key_id))[0] == RESTRICT_VIOLATION

    def test_truncate_is_rejected(self, engine: Engine) -> None:
        assert rejected(engine, text("TRUNCATE api_keys"))[0] == RESTRICT_VIOLATION
