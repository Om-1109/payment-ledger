"""AuditLog: append-only history of every payment status change.

Written in the same transaction as the change itself, so the log can never
disagree with the payments table (both commit or neither does). Like the
ledger, the database rejects UPDATE, DELETE and TRUNCATE (migration 0004).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from ledger.models.base import Base
from ledger.services.state_machine import PaymentStatus


def _status_enum(name: str) -> Enum:
    return Enum(
        PaymentStatus,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda e: [m.value for m in e],
    )


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), index=True
    )
    # NULL for the first row (the payment was just created by authorize).
    from_status: Mapped[PaymentStatus | None] = mapped_column(_status_enum("from_status"))
    to_status: Mapped[PaymentStatus] = mapped_column(_status_enum("to_status"))
    # Who did it. Week 2: "merchant:<uuid>" from the request body; Week 3: the JWT subject.
    actor: Mapped[str] = mapped_column(String(255))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
