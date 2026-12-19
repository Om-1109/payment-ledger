"""Request/response models (the API contract), separate from ORM models."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ledger.models import EntryKind, OwnerType
from ledger.services.state_machine import PaymentStatus


class AccountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown fields -> 422, not silently ignored

    owner_type: OwnerType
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


class PaymentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    merchant_id: uuid.UUID  # Week 3: comes from the JWT, not the body
    customer_id: uuid.UUID
    amount_paise: AmountPaise


class MerchantRequest(BaseModel):
    """Body of capture and void: only who is asking (until Week 3 auth)."""

    model_config = ConfigDict(extra="forbid")

    merchant_id: uuid.UUID


class RefundCreate(MerchantRequest):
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
