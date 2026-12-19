"""idempotency_keys and audit_log (append-only)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-19

idempotency_keys (ADR 0002):
- UNIQUE(merchant_id, key) is what makes retries safe under concurrency: only
  one transaction can insert a given key; the others wait for it, then see its
  committed row.
- No locked_at: the "lock" is the inserting transaction itself. If it
  crashes, Postgres rolls the row back, so a key can never stay stuck.
- A deferred trigger makes sure a *committed* row always has its response
  (else every retry would look "in progress" forever), and a BEFORE UPDATE
  trigger makes a stored response write-once.

audit_log: one row per status change, append-only like ledger_entries. The
0002 function ledger_reject_mutation() is generalised to name whichever table
fired it, and reused here.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = "('authorized', 'captured', 'partially_refunded', 'refunded', 'voided')"


def upgrade() -> None:
    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("merchant_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(255), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_body", JSONB(), nullable=True),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_idempotency_keys")),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["accounts.id"],
            name=op.f("fk_idempotency_keys_merchant_id_accounts"),
            ondelete="RESTRICT",
        ),
        # Its unique index also serves lookups by (merchant_id, key).
        sa.UniqueConstraint("merchant_id", "key", name=op.f("uq_idempotency_keys_merchant_id")),
        sa.CheckConstraint(
            "length(key) BETWEEN 1 AND 255", name=op.f("ck_idempotency_keys_key_length")
        ),
        sa.CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_idempotency_keys_request_hash_sha256_hex"),
        ),
        sa.CheckConstraint(
            "status_code BETWEEN 100 AND 599", name=op.f("ck_idempotency_keys_status_code_http")
        ),
        sa.CheckConstraint(
            "(response_body IS NULL) = (status_code IS NULL)",
            name=op.f("ck_idempotency_keys_response_complete"),
        ),
    )

    # At COMMIT, the row (as it is then) must hold a response.
    op.execute(
        """
        CREATE FUNCTION idempotency_check_response_stored() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM idempotency_keys WHERE id = NEW.id AND status_code IS NULL
            ) THEN
                RAISE EXCEPTION 'idempotency key % committed without a stored response', NEW.key
                    USING ERRCODE = 'check_violation',
                          CONSTRAINT = 'idempotency_keys_response_stored';
            END IF;
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER idempotency_keys_response_stored
        AFTER INSERT OR UPDATE ON idempotency_keys
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION idempotency_check_response_stored();
        """
    )

    # A stored response is final: replays must always return the same thing.
    op.execute(
        """
        CREATE FUNCTION idempotency_response_write_once() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status_code IS NOT NULL THEN
                RAISE EXCEPTION 'idempotency key % already has a stored response', OLD.key
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER idempotency_keys_write_once
        BEFORE UPDATE ON idempotency_keys
        FOR EACH ROW EXECUTE FUNCTION idempotency_response_write_once();
        """
    )

    op.create_table(
        "audit_log",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("from_status", sa.String(32), nullable=True),
        sa.Column("to_status", sa.String(32), nullable=False),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payments.id"],
            name=op.f("fk_audit_log_payment_id_payments"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(f"from_status IN {STATUSES}", name=op.f("ck_audit_log_from_status")),
        sa.CheckConstraint(f"to_status IN {STATUSES}", name=op.f("ck_audit_log_to_status")),
    )
    op.create_index(op.f("ix_audit_log_payment_id"), "audit_log", ["payment_id"])

    # Generalise the 0002 function: name whichever table fired it.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION ledger_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'restrict_violation',
                      HINT = 'Insert a new, correcting row instead.';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_log_no_update_delete
        BEFORE UPDATE OR DELETE ON audit_log
        FOR EACH ROW EXECUTE FUNCTION ledger_reject_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_log_no_truncate
        BEFORE TRUNCATE ON audit_log
        FOR EACH STATEMENT EXECUTE FUNCTION ledger_reject_mutation();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER audit_log_no_truncate ON audit_log")
    op.execute("DROP TRIGGER audit_log_no_update_delete ON audit_log")
    # Restore the 0002 version of the function exactly.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION ledger_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'ledger_entries is append-only: % is not allowed', TG_OP
                USING ERRCODE = 'restrict_violation',
                      HINT = 'Post a reversing entry instead.';
        END;
        $$;
        """
    )
    op.drop_index(op.f("ix_audit_log_payment_id"), table_name="audit_log")
    op.drop_table("audit_log")
    op.execute("DROP TRIGGER idempotency_keys_write_once ON idempotency_keys")
    op.execute("DROP FUNCTION idempotency_response_write_once()")
    op.execute("DROP TRIGGER idempotency_keys_response_stored ON idempotency_keys")
    op.execute("DROP FUNCTION idempotency_check_response_stored()")
    op.drop_table("idempotency_keys")
