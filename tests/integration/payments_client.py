"""A small typed client for /v1/payments, used by the property tests.

Why a wrapper: the stateful and concurrent tests send thousands of requests.
They should describe *what* they do (``capture(pid)``), not how a request is
built. When auth arrived (Week 3 step 6: a Bearer API key instead of
``merchant_id`` in the body/query), this file was the only place the
property tests needed changing.

It works with any ``httpx2.Client``: FastAPI's ``TestClient`` (in-process) or
a plain ``httpx2.Client`` pointed at a real uvicorn server (concurrency).
Each call uses a fresh Idempotency-Key unless one is passed, because the
property tests are about the payment rules, not about replays.
"""

import uuid
from dataclasses import dataclass
from typing import Any

import httpx2

from tests.integration.conftest import Merchant


def new_key() -> str:
    return f"prop-{uuid.uuid4()}"


@dataclass(frozen=True, slots=True)
class PaymentsClient:
    http: httpx2.Client
    merchant: Merchant  # every request is sent with this merchant's API key

    @property
    def merchant_id(self) -> uuid.UUID:
        return self.merchant.id

    def _post(self, path: str, body: dict[str, Any], key: str | None) -> httpx2.Response:
        return self.http.post(
            path,
            json=body,
            headers={**self.merchant.headers, "Idempotency-Key": key or new_key()},
        )

    def authorize(
        self, customer_id: uuid.UUID, amount_paise: int, key: str | None = None
    ) -> httpx2.Response:
        return self._post(
            "/v1/payments",
            {"customer_id": str(customer_id), "amount_paise": amount_paise},
            key,
        )

    def capture(self, payment_id: uuid.UUID, key: str | None = None) -> httpx2.Response:
        return self._post(f"/v1/payments/{payment_id}/capture", {}, key)

    def refund(
        self, payment_id: uuid.UUID, amount_paise: int | None = None, key: str | None = None
    ) -> httpx2.Response:
        """Partial refund of ``amount_paise``; ``None`` = refund whatever is left."""
        body = {} if amount_paise is None else {"amount_paise": amount_paise}
        return self._post(f"/v1/payments/{payment_id}/refund", body, key)

    def void(self, payment_id: uuid.UUID, key: str | None = None) -> httpx2.Response:
        return self._post(f"/v1/payments/{payment_id}/void", {}, key)

    def get(self, payment_id: uuid.UUID) -> httpx2.Response:
        return self.http.get(f"/v1/payments/{payment_id}", headers=self.merchant.headers)
