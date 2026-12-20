"""api_keys for merchant authentication

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-20

api_keys (ADR 0004): one row per API key ever issued to a merchant.
- Only the sha256 of the key is stored. The key is 256 random bits, so the
  hash can't be brute-forced, and it can be looked up by its UNIQUE index.
- ``prefix`` (``sk_`` + 8 characters) identifies a key in lists and logs
  without revealing it.
- Revocation is one-way, enforced by a trigger: the only allowed UPDATE sets
  ``revoked_at`` once, from NULL. No un-revoking, no changing the hash or the
  merchant, no DELETE or TRUNCATE, so the table is a full history of keys.
- That ``merchant_id`` points at a *merchant* account (not a customer) is
  checked in the service, as for payments.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("merchant_id", sa.Uuid(), nullable=False),
        sa.Column("prefix", sa.String(16), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_keys")),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["accounts.id"],
            name=op.f("fk_api_keys_merchant_id_accounts"),
            ondelete="RESTRICT",
        ),
        # Its unique index is also the lookup path on every authenticated request.
        sa.UniqueConstraint("key_hash", name=op.f("uq_api_keys_key_hash")),
        sa.CheckConstraint(
            "key_hash ~ '^[0-9a-f]{64}$'", name=op.f("ck_api_keys_key_hash_sha256_hex")
        ),
        sa.CheckConstraint(
            "prefix ~ '^sk_[A-Za-z0-9_-]{8}$'", name=op.f("ck_api_keys_prefix_format")
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name=op.f("ck_api_keys_revoked_after_created"),
        ),
    )
    op.create_index(op.f("ix_api_keys_merchant_id"), "api_keys", ["merchant_id"])

    op.execute(
        """
        CREATE FUNCTION api_keys_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE'
               AND OLD.revoked_at IS NULL
               AND NEW.revoked_at IS NOT NULL
               AND (NEW.id, NEW.merchant_id, NEW.prefix, NEW.key_hash, NEW.created_at)
                   IS NOT DISTINCT FROM
                   (OLD.id, OLD.merchant_id, OLD.prefix, OLD.key_hash, OLD.created_at)
            THEN
                RETURN NEW;  -- the one allowed change: revoke an active key
            END IF;
            RAISE EXCEPTION 'api_keys: % is not allowed (the only change is revoking, once)', TG_OP
                USING ERRCODE = 'restrict_violation',
                      HINT = 'Revoke the key and issue a new one instead.';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER api_keys_revoke_only
        BEFORE UPDATE OR DELETE ON api_keys
        FOR EACH ROW EXECUTE FUNCTION api_keys_guard();
        """
    )
    op.execute(
        """
        CREATE TRIGGER api_keys_no_truncate
        BEFORE TRUNCATE ON api_keys
        FOR EACH STATEMENT EXECUTE FUNCTION api_keys_guard();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER api_keys_no_truncate ON api_keys")
    op.execute("DROP TRIGGER api_keys_revoke_only ON api_keys")
    op.execute("DROP FUNCTION api_keys_guard()")
    op.drop_index(op.f("ix_api_keys_merchant_id"), table_name="api_keys")
    op.drop_table("api_keys")
