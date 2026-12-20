"""Request/response models (the API contract), separate from ORM models."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ledger.models import EntryKind, OwnerType
from ledger.services.state_machine import PaymentStatus


class AccountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown fields -> 422, not silently ignored

    # Merchants are created only by the admin CLI, with their API key
    # (ADR 0004). Through the API, a merchant can only create customers.
    owner_type: Literal["customer"] = "customer"
    currency: Literal["INR"] = "INR"


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    owner_type: OwnerType
    currency: str
    created_at: datetime


class BalanceOut(BaseModel):
    account_id: uuid.UUID
    currency: str
    balance_paise: int


class HealthOut(BaseModel):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unreachable"]


# ---------------------------------------------------------------- payments

# Strict: JSON 100.0, "100" and true are all rejected (ADR 0001). Pydantic's
# default lax mode would silently accept 100.0 as 100.
# le=BIGINT max, so an absurd amount is a 422, not a DB overflow (500).
BIGINT_MAX = 2**63 - 1
AmountPaise = Annotated[int, Field(strict=True, gt=0, le=BIGINT_MAX)]


# No merchant_id in any body: the merchant is whoever owns the API key. With
# extra="forbid", a body that still names a merchant_id is a 422, so a caller
# can't even *try* to act as another merchant.


class PaymentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: uuid.UUID
    amount_paise: AmountPaise


class EmptyBody(BaseModel):
    """Body of capture and void: nothing to send. ``{}`` and no body are both fine."""

    model_config = ConfigDict(extra="forbid")


class RefundCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_paise: AmountPaise | None = None  # missing = refund everything still refundable


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    merchant_id: uuid.UUID
    customer_id: uuid.UUID
    amount_paise: int
    refunded_paise: int
    status: PaymentStatus
    created_at: datetime
    updated_at: datetime


class LedgerEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    account_id: uuid.UUID
    amount_paise: int
    kind: EntryKind
    created_at: datetime


class PaymentDetailOut(PaymentOut):
    entries: list[LedgerEntryOut]


class ErrorBody(BaseModel):
    code: str
    message: str


class ErrorOut(BaseModel):
    error: ErrorBody
