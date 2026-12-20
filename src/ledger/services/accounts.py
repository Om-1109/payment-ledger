"""Account use cases. Like every service: never begins or commits."""

from sqlalchemy.orm import Session

from ledger.models import Account, OwnerType


def create_account(session: Session, owner_type: OwnerType, currency: str) -> Account:
    """Add an account in the caller's transaction; id and created_at are filled in."""
    account = Account(owner_type=owner_type, currency=currency)
    session.add(account)
    session.flush()  # INSERT ... RETURNING fills id / created_at from the DB
    return account
