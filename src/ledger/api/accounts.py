"""/v1/accounts endpoints. Every route needs a merchant API key.

- ``POST``: a merchant creates *customer* accounts. Merchants themselves are
  created only by the admin CLI, together with their first key (ADR 0004).
- ``GET .../balance``: only for the caller's own merchant account. Anything
  else is 404, including customers: a customer isn't owned by any merchant,
  and its balance includes payments to other merchants, so showing it would
  leak them. (Customer and admin access: planned.)
"""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from ledger.api.auth import REQUIRE_MERCHANT, MerchantDep
from ledger.api.docs import AccountCreateBody, AccountIdPath
from ledger.api.ratelimit import RATE_LIMIT
from ledger.api.schemas import AccountOut, BalanceOut
from ledger.db.session import get_session
from ledger.models import OwnerType
from ledger.services.accounts import create_account
from ledger.services.balance import get_account_balance
from ledger.services.errors import NotFound

# Auth, then the rate limit (which depends on auth, so it can't run first).
router = APIRouter(
    prefix="/v1/accounts", tags=["accounts"], dependencies=[REQUIRE_MERCHANT, RATE_LIMIT]
)

SessionDep = Annotated[Session, Depends(get_session)]


@router.post("", response_model=AccountOut, status_code=status.HTTP_201_CREATED)
def post_account(body: AccountCreateBody, session: SessionDep) -> AccountOut:
    with session.begin():  # committed here, before the 201 is built
        account = create_account(
            session, owner_type=OwnerType(body.owner_type), currency=body.currency
        )
    return AccountOut.model_validate(account)


@router.get("/{account_id}/balance", response_model=BalanceOut)
def get_balance(
    account_id: AccountIdPath, merchant: MerchantDep, session: SessionDep
) -> BalanceOut:
    if account_id != merchant.merchant_id:
        raise NotFound("account not found")  # not "forbidden": don't confirm it exists
    with session.begin():
        balance = get_account_balance(session, account_id)
    if balance is None:
        raise NotFound("account not found")
    return BalanceOut(
        account_id=balance.account_id,
        currency=balance.currency,
        balance_paise=balance.balance_paise,
    )
