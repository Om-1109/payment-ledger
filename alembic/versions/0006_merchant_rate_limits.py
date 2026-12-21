"""merchant_rate_limits: per-merchant rate-limit overrides

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-21

merchant_rate_limits (Week 4 D4, step 6): a merchant's own token-bucket
limits, overriding the global RATE_LIMIT_* settings. For the public demo
merchant, whose published key needs a much stricter limit.
- At most one row per merchant (merchant_id is the primary key); no row =
  the global default.
- ``refill_per_min`` is tokens per minute, so a limit can be slower than one
  request per second. Bounds match the global settings (burst <= 100,000;
  100,000/s = 6,000,000/min).
- A config table, not history: rows are updated in place and deleted to go
  back to the default, so no append-only trigger.
- That ``merchant_id`` points at a *merchant* account is checked in the
  service, as for api_keys and payments.

Deploy safety (runbook, "Deploy"): migrations run before the new version
starts while the old one still serves. The old code never reads this table,
so adding it is backward-compatible.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "merchant_rate_limits",
        sa.Column("merchant_id", sa.Uuid(), nullable=False),
        sa.Column("burst", sa.Integer(), nullable=False),
        sa.Column("refill_per_min", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("merchant_id", name=op.f("pk_merchant_rate_limits")),
        sa.ForeignKeyConstraint(
            ["merchant_id"],
            ["accounts.id"],
            name=op.f("fk_merchant_rate_limits_merchant_id_accounts"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "burst BETWEEN 1 AND 100000", name=op.f("ck_merchant_rate_limits_burst_range")
        ),
        sa.CheckConstraint(
            "refill_per_min BETWEEN 1 AND 6000000",
            name=op.f("ck_merchant_rate_limits_refill_per_min_range"),
        ),
    )


def downgrade() -> None:
    # Refuse while any merchant has its own limit: dropping the table would
    # silently put those merchants (the public demo's published key included)
    # back on the global default, whose storage growth could fill the demo
    # database in an estimated day (ADR 0008). Clear them first, deliberately:
    #   python -m ledger.cli clear-rate-limit --merchant-id <uuid>
    # Raising here rolls the whole downgrade back (Postgres DDL is transactional).
    overridden = (
        op.get_bind().execute(sa.text("SELECT count(*) FROM merchant_rate_limits")).scalar_one()
    )
    if overridden:
        raise RuntimeError(
            f"refusing to downgrade 0006: {overridden} merchant(s) have their own rate limit "
            "in merchant_rate_limits; dropping it would put them on the global default. "
            "Clear them first (python -m ledger.cli clear-rate-limit --merchant-id <uuid>)."
        )
    op.drop_table("merchant_rate_limits")
