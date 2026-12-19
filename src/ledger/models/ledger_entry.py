"""LedgerEntry: one leg of a double-entry money movement.

Positive amount = money into the account, negative = money out. The entries
for each payment must sum to zero; the database enforces this at COMMIT with a
deferred constraint trigger (migration 0002), and the table is append-only.
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Enum, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from ledger.models.base import Base


class EntryKind(enum.StrEnum):
    """Why the entry exists. Authorize and void post nothing (ADR 0003)."""

    CAPTURE = "capture"
    REFUND = "refund"


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (CheckConstraint("amount_paise <> 0", name="amount_nonzero"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[EntryKind] = mapped_column(
        Enum(
            EntryKind,
            name="kind",
            native_enum=False,
            create_constraint=True,
            length=16,
            values_callable=lambda e: [m.value for m in e],
        )
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
