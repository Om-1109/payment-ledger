"""What /docs shows: the "Start here" guide and the pre-filled examples.

Docs only: these change the OpenAPI schema, never how a request is validated
or answered (tests/unit/test_openapi_docs.py checks every example still
validates against its model).

What is deliberately NOT pre-filled:

- **Idempotency-Key.** Every visitor shares the demo merchant, so a fixed
  example key would be sent by everyone who presses Execute: they would get
  a stranger's stored response, or a 422 for a different body (ADR 0002).
  Its description says to make a new UUID instead.
- **Path ids** (payment_id, account_id). Only an id the caller created
  works, so a sample id would only ever answer 404. Their descriptions say
  which step the id comes from.
"""

import uuid
from typing import Annotated

from fastapi import Body, Path
from fastapi.openapi.models import Example
from pydantic import BaseModel

from ledger.api.schemas import AccountCreate, EmptyBody, PaymentCreate, RefundCreate
from ledger.config import Settings

GITHUB_URL = "https://github.com/Om-1109/payment-ledger"

# Swagger UI's own placeholder UUID: recognisably a sample, to be replaced.
SAMPLE_CUSTOMER_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"

# ------------------------------------------------------------------ bodies

ACCOUNT_CREATE_EXAMPLES: dict[str, Example] = {
    "customer": {
        "summary": "A new customer (no fields needed)",
        "value": {},
    },
}

PAYMENT_CREATE_EXAMPLES: dict[str, Example] = {
    "rs_500": {
        "summary": "Authorize Rs 500.00 (50000 paise)",
        "description": "Replace `customer_id` with the `id` from step 2. "
        'Amounts are whole paise: `50000.0` or `"50000"` is refused.',
        "value": {"customer_id": SAMPLE_CUSTOMER_ID, "amount_paise": 50000},
    },
}

EMPTY_BODY_EXAMPLES: dict[str, Example] = {
    "empty": {
        "summary": "No body needed",
        "value": {},
    },
}

REFUND_CREATE_EXAMPLES: dict[str, Example] = {
    "partial": {
        "summary": "Refund Rs 200.00 (20000 paise)",
        "value": {"amount_paise": 20000},
    },
    "everything": {
        "summary": "Refund everything still refundable",
        "value": {},
    },
}

# The model each set of examples must validate against (checked by a test).
EXAMPLES_BY_MODEL: list[tuple[type[BaseModel], dict[str, Example]]] = [
    (AccountCreate, ACCOUNT_CREATE_EXAMPLES),
    (PaymentCreate, PAYMENT_CREATE_EXAMPLES),
    (EmptyBody, EMPTY_BODY_EXAMPLES),
    (RefundCreate, REFUND_CREATE_EXAMPLES),
]

AccountCreateBody = Annotated[AccountCreate, Body(openapi_examples=ACCOUNT_CREATE_EXAMPLES)]
PaymentCreateBody = Annotated[PaymentCreate, Body(openapi_examples=PAYMENT_CREATE_EXAMPLES)]
OptionalEmptyBody = Annotated[EmptyBody | None, Body(openapi_examples=EMPTY_BODY_EXAMPLES)]
OptionalRefundBody = Annotated[RefundCreate | None, Body(openapi_examples=REFUND_CREATE_EXAMPLES)]

# ------------------------------------------------------------------ path ids

PaymentIdPath = Annotated[
    uuid.UUID,
    Path(description="The payment's `id`, from the response of step 3 (`POST /v1/payments`)."),
]
AccountIdPath = Annotated[
    uuid.UUID,
    Path(description="Your merchant id: the only account whose balance a key can read."),
]

IDEMPOTENCY_KEY_DESCRIPTION = (
    "A **new UUID for every request** (e.g. `uuidgen` in a terminal, or any online UUID "
    "generator). Resending the same key with the same body replays the first answer instead "
    "of doing it twice. On the demo, a made-up key like `test` may already be someone else's."
)

# ------------------------------------------------------------------ the guide


def description(settings: Settings) -> str:
    """The text at the top of /docs. Names the demo key only if one is configured."""
    if settings.demo_api_key is not None:
        key = settings.demo_api_key.get_secret_value()
        step_1 = (
            f"Press **Authorize** (right), paste the demo key `{key}` and press Authorize. "
            "It is public on purpose: no real money, and it has its own strict rate limit."
        )
    else:
        step_1 = "Press **Authorize** (right) and paste a merchant API key."
    return f"""\
A payments API that can never charge a customer twice or lose money.
Every money movement is a pair of ledger entries that the database forces to sum to zero.

**Prefer buttons? Try the [guided playground](/playground).** Source and design notes:
[GitHub]({GITHUB_URL}).

## Start here: steps 1-6

On each endpoint: **Try it out**, fill in what the step says, **Execute**.

1. **Log in.** {step_1}
2. **Create a customer.** `POST /v1/accounts` (the body `{{}}` is pre-filled). Copy the `id`.
3. **Authorize Rs 500.** `POST /v1/payments`: put the `id` from step 2 in `customer_id`,
   and a new UUID in `Idempotency-Key`. Copy the payment's `id`.
4. **Capture.** `POST /v1/payments/{{payment_id}}/capture` with that id and a new
   `Idempotency-Key`: the money moves.
5. **Refund Rs 200.** `POST /v1/payments/{{payment_id}}/refund`, example body
   `{{"amount_paise": 20000}}`, a new `Idempotency-Key`.
6. **See the ledger.** `GET /v1/payments/{{payment_id}}`: four entries that sum to zero.

Then try to break it: run step 3 again with the **same** `Idempotency-Key` (you get the
same payment back, not a second one), or refund more than was captured (refused).

## Good to know

- **Money is integer paise**: `50000` = Rs 500.00. Decimals such as `500.0` are refused.
- **Every payment write needs an `Idempotency-Key`.** Retrying with the same key never
  does the work twice.
- **Errors** always look like `{{"error": {{"code": "...", "message": "..."}}}}`.
- **Rate limit:** each merchant has a token bucket. A `429` says how long to wait in
  `Retry-After`. On the public demo every visitor shares one bucket.
- **The free server sleeps** when idle: the first request can take up to a minute.
"""
