"""Payment: one customer-to-merchant payment and where it is in its lifecycle.

The row holds the *state* (status, how much was refunded). The *money* lives in
ledger_entries, linked by ledger_entries.payment_id. Status moves are decided
only by ``ledger.services.state_machine``; the CHECKs below are a backstop so
even a buggy code path can't store an impossible combination.
"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Enum, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from ledger.models.base import Base
from ledger.services.state_machine import PaymentStatus

# Ties status to refunded_paise, so e.g. "refunded" with nothing refunded can't exist.
STATUS_MATCHES_REFUNDED = """
(status IN ('authorized', 'captured', 'voided') AND refunded_paise = 0)
OR (status = 'partially_refunded' AND refunded_paise > 0 AND refunded_paise < amount_paise)
OR (status = 'refunded' AND refunded_paise = amount_paise)
"""


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint("refunded_paise >= 0", name="refunded_nonnegative"),
        CheckConstraint("refunded_paise <= amount_paise", name="refunded_lte_amount"),
        CheckConstraint("merchant_id <> customer_id", name="merchant_ne_customer"),
        CheckConstraint(STATUS_MATCHES_REFUNDED, name="status_matches_refunded"),
    )
    # Fetch server-set columns (created_at, updated_at) via RETURNING on the same
    # INSERT/UPDATE, instead of lazily re-SELECTing them after COMMIT.
    # (RUF012: SQLAlchemy reads this dict once at class creation; it is never mutated.)
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    refunded_paise: Mapped[int] = mapped_column(BigInteger, server_default="0")
    status: Mapped[PaymentStatus] = mapped_column(
        Enum(
            PaymentStatus,
            name="status",
            native_enum=False,
            create_constraint=True,
            length=32,
            values_callable=lambda e: [m.value for m in e],
        )
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # onupdate: SQLAlchemy adds "updated_at = now()" to every ORM UPDATE of this row.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
