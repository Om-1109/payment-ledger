"""Balance: derived from ledger entries, never stored.

The SUM runs in Postgres (one indexed query, no rows shipped to Python).
Postgres returns SUM(bigint) as NUMERIC (to avoid overflow), which psycopg
gives us as ``Decimal``; ``to_paise`` turns that into an exact ``int``.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ledger.models import Account, LedgerEntry


def to_paise(raw_sum: Decimal | int | None) -> int:
    """Convert a database SUM result to integer paise, refusing anything inexact.

    ``None`` means "no entries" -> 0. Floats are rejected outright: money must
    never pass through binary floating point.
    """
    if raw_sum is None:
        return 0
    if isinstance(raw_sum, bool) or not isinstance(raw_sum, int | Decimal):
        raise TypeError(f"expected int or Decimal paise, got {type(raw_sum).__name__}")
    if isinstance(raw_sum, Decimal) and raw_sum != raw_sum.to_integral_value():
        raise ValueError(f"paise must be a whole number, got {raw_sum}")
    return int(raw_sum)


@dataclass(frozen=True, slots=True)
class AccountBalance:
    account_id: uuid.UUID
    currency: str
    balance_paise: int


def get_account_balance(session: Session, account_id: uuid.UUID) -> AccountBalance | None:
    """Return the account's balance, or None if the account does not exist."""
    stmt = (
        select(Account.currency, func.sum(LedgerEntry.amount_paise))
        .outerjoin(LedgerEntry, LedgerEntry.account_id == Account.id)
        .where(Account.id == account_id)
        .group_by(Account.id)
    )
    row = session.execute(stmt).one_or_none()
    if row is None:
        return None
    currency, raw_sum = row
    return AccountBalance(account_id=account_id, currency=currency, balance_paise=to_paise(raw_sum))
