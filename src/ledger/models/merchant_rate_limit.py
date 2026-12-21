"""MerchantRateLimit: one merchant's own token-bucket limits (Week 4 D4, step 6).

A row overrides the global ``RATE_LIMIT_BURST`` / ``RATE_LIMIT_REFILL_PER_S``
for one merchant; no row means the global default. Used for the public demo
merchant, whose published key gets a much stricter limit. Overrides may be
looser or stricter than the default (operator-only, via the CLI).

Configuration, not history: unlike the ledger, audit_log and api_keys, rows
are updated in place and deleted to go back to the default.

The refill is in tokens **per minute**, so a limit can be slower than one
request per second (the demo: 6 per minute). The bounds match the global
settings: burst <= 100,000, and 100,000 per second = 6,000,000 per minute.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, func
from sqlalchemy.orm import Mapped, mapped_column

from ledger.models.base import Base

MAX_BURST = 100_000
MAX_REFILL_PER_MIN = 6_000_000


class MerchantRateLimit(Base):
    __tablename__ = "merchant_rate_limits"
    __table_args__ = (
        CheckConstraint(f"burst BETWEEN 1 AND {MAX_BURST}", name="burst_range"),
        CheckConstraint(
            f"refill_per_min BETWEEN 1 AND {MAX_REFILL_PER_MIN}", name="refill_per_min_range"
        ),
    )

    # One row per merchant at most: the primary key is the merchant. That it
    # is a *merchant* account (not a customer) is checked in the service, as
    # for api_keys and payments.
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), primary_key=True
    )
    burst: Mapped[int] = mapped_column(Integer)  # bucket size: the largest burst
    refill_per_min: Mapped[int] = mapped_column(Integer)  # tokens added per minute
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
