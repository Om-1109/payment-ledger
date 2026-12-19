"""Request/response models (the API contract), separate from ORM models."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ledger.models import OwnerType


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
