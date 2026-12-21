"""Per-merchant rate-limit overrides (merchant_rate_limits, migration 0006).

Set by an operator through the CLI, never through the API: a merchant must
not be able to raise its own limit. Overrides may be looser or stricter than
the global default (Week 4 step 6, decision C). Auth reads them with the API
key on every request, so a change applies from the next request whose auth
lookup starts after the COMMIT.

Like every service, these functions never begin or commit.
"""

import uuid

from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ledger.models import Account, MerchantRateLimit, OwnerType
from ledger.ratelimit import BucketLimit
from ledger.services.payments import InvalidAccount


def _require_merchant(session: Session, merchant_id: uuid.UUID) -> None:
    account = session.get(Account, merchant_id)
    if account is None or account.owner_type != OwnerType.MERCHANT:
        raise InvalidAccount("merchant_id must be an existing merchant account")


def set_rate_limit(
    session: Session, merchant_id: uuid.UUID, limit: BucketLimit
) -> MerchantRateLimit:
    """Give a merchant its own limit, replacing any earlier one.

    One statement (INSERT ... ON CONFLICT DO UPDATE): two operators setting a
    limit at once can't both try to INSERT; the last COMMIT wins.
    """
    _require_merchant(session, merchant_id)
    stmt = insert(MerchantRateLimit).values(
        merchant_id=merchant_id, burst=limit.burst, refill_per_min=limit.refill_per_min
    )
    upsert = stmt.on_conflict_do_update(
        index_elements=[MerchantRateLimit.merchant_id],
        set_={
            "burst": stmt.excluded.burst,
            "refill_per_min": stmt.excluded.refill_per_min,
            "updated_at": func.now(),
        },
    ).returning(MerchantRateLimit)
    # populate_existing: a row already in this session gets the new values.
    return session.scalars(upsert, execution_options={"populate_existing": True}).one()


def clear_rate_limit(session: Session, merchant_id: uuid.UUID) -> bool:
    """Back to the global default. False if the merchant had no override."""
    _require_merchant(session, merchant_id)
    deleted = session.execute(
        delete(MerchantRateLimit)
        .where(MerchantRateLimit.merchant_id == merchant_id)
        .returning(MerchantRateLimit.merchant_id)
    ).first()
    return deleted is not None
