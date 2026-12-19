"""payments table; ledger_entries gets kind and an FK to payments

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-19

- payments: amount and refunded amount in BIGINT paise, status as VARCHAR +
  CHECK. Extra CHECKs are a backstop for the service layer: amount > 0,
  0 <= refunded <= amount, merchant <> customer, and status consistent with
  refunded_paise.
- ledger_entries.kind (capture | refund): says why each entry exists.
- ledger_entries.payment_id -> payments.id, so an entry can't point at a
  payment that doesn't exist.

Requires an EMPTY ledger: Week 1 rows have no payment row (the FK would fail)
and no kind (NOT NULL would fail). The ledger is append-only, so we can't
backfill or delete them; reset the dev database instead.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUS_MATCHES_REFUNDED = """
(status IN ('authorized', 'captured', 'voided') AND refunded_paise = 0)
OR (status = 'partially_refunded' AND refunded_paise > 0 AND refunded_paise < amount_paise)
OR (status = 'refunded' AND refunded_paise = amount_paise)
"""


def upgrade() -> None:
    # Fail early with a clear message instead of a confusing FK/NOT NULL error.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM ledger_entries) THEN
                RAISE EXCEPTION 'migration 0003 needs an empty ledger_entries table'
                    USING HINT = 'Week 1 rows have no payment. Reset the dev database.';
            END IF;
        END;
        $$;
        """
    )

    op.create_table(
        "payments",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("merchant_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("amount_paise", sa.BigInteger(), nullable=False),
        sa.Column("refunded_paise", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payments")),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["accounts.id"],
            name=op.f("fk_payments_merchant_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["accounts.id"],
            name=op.f("fk_payments_customer_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("amount_paise > 0", name=op.f("ck_payments_amount_positive")),
        sa.CheckConstraint("refunded_paise >= 0", name=op.f("ck_payments_refunded_nonnegative")),
        sa.CheckConstraint(
            "refunded_paise <= amount_paise", name=op.f("ck_payments_refunded_lte_amount")
        ),
        sa.CheckConstraint(
            "merchant_id <> customer_id", name=op.f("ck_payments_merchant_ne_customer")
        ),
        sa.CheckConstraint(
            STATUS_MATCHES_REFUNDED, name=op.f("ck_payments_status_matches_refunded")
        ),
        sa.CheckConstraint(
            "status IN ('authorized', 'captured', 'partially_refunded', 'refunded', 'voided')",
            name=op.f("ck_payments_status"),
        ),
    )
    op.create_index(op.f("ix_payments_merchant_id"), "payments", ["merchant_id"])
    op.create_index(op.f("ix_payments_customer_id"), "payments", ["customer_id"])

    op.add_column("ledger_entries", sa.Column("kind", sa.String(16), nullable=False))
    op.create_check_constraint(
        op.f("ck_ledger_entries_kind"), "ledger_entries", "kind IN ('capture', 'refund')"
    )
    op.create_foreign_key(
        op.f("fk_ledger_entries_payment_id_payments"),
        "ledger_entries",
        "payments",
        ["payment_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_ledger_entries_payment_id_payments"), "ledger_entries", type_="foreignkey"
    )
    op.drop_constraint(op.f("ck_ledger_entries_kind"), "ledger_entries", type_="check")
    op.drop_column("ledger_entries", "kind")
    op.drop_index(op.f("ix_payments_customer_id"), table_name="payments")
    op.drop_index(op.f("ix_payments_merchant_id"), table_name="payments")
    op.drop_table("payments")
