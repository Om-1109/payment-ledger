"""/v1/accounts endpoints."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from ledger.api.schemas import AccountCreate, AccountOut, BalanceOut
from ledger.db.session import get_session
from ledger.services.accounts import create_account
from ledger.services.balance import get_account_balance

router = APIRouter(prefix="/v1/accounts", tags=["accounts"])

SessionDep = Annotated[Session, Depends(get_session)]


@router.post("", response_model=AccountOut, status_code=status.HTTP_201_CREATED)
def post_account(body: AccountCreate, session: SessionDep) -> AccountOut:
    account = create_account(session, owner_type=body.owner_type, currency=body.currency)
    return AccountOut.model_validate(account)


@router.get("/{account_id}/balance", response_model=BalanceOut)
def get_balance(account_id: uuid.UUID, session: SessionDep) -> BalanceOut:
    balance = get_account_balance(session, account_id)
    if balance is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="account not found")
    return BalanceOut(
        account_id=balance.account_id,
        currency=balance.currency,
        balance_paise=balance.balance_paise,
    )
