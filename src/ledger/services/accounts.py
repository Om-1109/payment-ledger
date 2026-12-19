"""Account use cases."""

from sqlalchemy.orm import Session

from ledger.models import Account, OwnerType


def create_account(session: Session, owner_type: OwnerType, currency: str) -> Account:
    """Create an account in its own transaction and return it (committed)."""
    account = Account(owner_type=owner_type, currency=currency)
    with session.begin():
        session.add(account)
        session.flush()  # INSERT ... RETURNING fills id / created_at from the DB
    return account
