"""Account: something that can hold money (a merchant or a customer)."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Enum, String, func
from sqlalchemy.orm import Mapped, mapped_column

from ledger.models.base import Base


class OwnerType(enum.StrEnum):
    MERCHANT = "merchant"
    CUSTOMER = "customer"


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (CheckConstraint("currency = 'INR'", name="currency_inr"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    # VARCHAR + CHECK rather than a native Postgres ENUM: easier to change later.
    owner_type: Mapped[OwnerType] = mapped_column(
        Enum(
            OwnerType,
            name="owner_type",
            native_enum=False,
            create_constraint=True,
            length=16,
            values_callable=lambda e: [m.value for m in e],
        )
    )
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
