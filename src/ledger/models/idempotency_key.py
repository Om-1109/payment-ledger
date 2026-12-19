"""IdempotencyKey: one row per (merchant, Idempotency-Key header) ever processed.

How it is used (ADR 0002): the request's own transaction INSERTs this row
first. UNIQUE(merchant_id, key) means a concurrent duplicate's INSERT waits
for us; when we COMMIT, it sees our stored response and replays it; if we
roll back, the row vanishes with us and the duplicate proceeds. The response
is filled in before COMMIT, so a committed row always has one (enforced by a
deferred trigger in migration 0004), and once stored it can't be changed.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ledger.models.base import Base

MAX_KEY_LENGTH = 255


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("merchant_id", "key"),
        CheckConstraint(f"length(key) BETWEEN 1 AND {MAX_KEY_LENGTH}", name="key_length"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="request_hash_sha256_hex"),
        CheckConstraint("status_code BETWEEN 100 AND 599", name="status_code_http"),
        CheckConstraint(
            "(response_body IS NULL) = (status_code IS NULL)", name="response_complete"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    merchant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("accounts.id", ondelete="RESTRICT"))
    key: Mapped[str] = mapped_column(String(MAX_KEY_LENGTH))
    # sha256 of method + path + canonical body: same key, different request -> 422.
    request_hash: Mapped[str] = mapped_column(String(64))
    # NULL only inside the transaction that is still doing the work.
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status_code: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
