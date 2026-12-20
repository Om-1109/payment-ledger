"""A bounded wait for the payment row lock (Week 3 step 9, D6).

Another transaction holds ``FOR UPDATE`` on the payment. With
``payment_lock_timeout_ms=200`` the request gives up quickly with 409
``concurrency_conflict`` + ``Retry-After``, saves nothing, and does **not**
use up its idempotency key: once the lock is free, the same key runs for real.

**No hang if the timeout is missing:** the holder lets go after
``HOLD_AT_MOST_S`` whatever happens. Without the timeout, the request would
wait for that and then succeed, so the test fails on the status (200, not
409) instead of hanging.
"""

import time
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, func, select

from ledger.config import Settings
from ledger.main import create_app
from ledger.models import AuditLog, IdempotencyKey, LedgerEntry, Payment
from tests.integration.conftest import Merchant, create_merchant, insert_account
from tests.integration.row_lock import HOLD_AT_MOST_S, row_locked

LOCK_TIMEOUT_MS = 200


@pytest.fixture(scope="module")
def client(database_url: str) -> Iterator[TestClient]:
    settings = Settings(
        database_url=database_url,
        rate_limit_enabled=False,
        payment_lock_timeout_ms=LOCK_TIMEOUT_MS,
    )
    with TestClient(create_app(settings)) as c:
        yield c


def post(client: TestClient, merchant: Merchant, path: str, key: str, body: object) -> Response:
    return client.post(path, json=body, headers={**merchant.headers, "Idempotency-Key": key})


def snapshot(engine: Engine, payment_id: uuid.UUID) -> tuple[str, int, int, int]:
    """(status, refunded_paise, ledger entries, audit rows) of one payment."""
    with engine.connect() as conn:
        status, refunded = conn.execute(
            select(Payment.status, Payment.refunded_paise).where(Payment.id == payment_id)
        ).one()
        n_entries = conn.execute(
            select(func.count()).where(LedgerEntry.payment_id == payment_id)
        ).scalar_one()
        n_audit = conn.execute(
            select(func.count()).where(AuditLog.payment_id == payment_id)
        ).scalar_one()
    return str(status), int(refunded), int(n_entries), int(n_audit)


def stored_keys(engine: Engine, key: str) -> int:
    with engine.connect() as conn:
        n: int = conn.execute(
            select(func.count()).select_from(IdempotencyKey).where(IdempotencyKey.key == key)
        ).scalar_one()
    return n


# (operation, its path suffix, its body, whether the payment must be captured first)
OPERATIONS = [
    ("capture", "capture", {}, False),
    ("void", "void", {}, False),
    ("refund", "refund", {"amount_paise": 40}, True),
]


@pytest.mark.parametrize(
    ("suffix", "body", "captured_first"),
    [op[1:] for op in OPERATIONS],
    ids=[op[0] for op in OPERATIONS],
)
def test_a_held_lock_gives_409_quickly_and_the_key_stays_usable(
    client: TestClient,
    engine: Engine,
    suffix: str,
    body: dict[str, int],
    captured_first: bool,
) -> None:
    merchant = create_merchant(engine)
    customer = insert_account(engine)
    created = post(
        client,
        merchant,
        "/v1/payments",
        f"key-{uuid.uuid4()}",
        {"customer_id": str(customer), "amount_paise": 100},
    )
    assert created.status_code == 201, created.text
    payment_id = uuid.UUID(created.json()["id"])
    path = f"/v1/payments/{payment_id}/{suffix}"
    if captured_first:
        captured = post(client, merchant, f"/v1/payments/{payment_id}/capture", "cap", {})
        assert captured.status_code == 200, captured.text

    key = f"key-{uuid.uuid4()}"
    before = snapshot(engine, payment_id)

    with row_locked(engine, payment_id):
        started = time.monotonic()
        refused = post(client, merchant, path, key, body)
        elapsed = time.monotonic() - started

    assert refused.status_code == 409, refused.text
    assert refused.json() == {
        "error": {"code": "concurrency_conflict", "message": "concurrent request, retry"}
    }
    assert refused.headers["Retry-After"] == "1"
    # It really waited for the lock, and gave up long before the holder did.
    assert LOCK_TIMEOUT_MS / 1000 <= elapsed < HOLD_AT_MOST_S / 2, elapsed

    # The whole transaction rolled back: nothing saved, key included.
    assert snapshot(engine, payment_id) == before
    assert stored_keys(engine, key) == 0

    # Lock released: the same key runs for real.
    retried = post(client, merchant, path, key, body)
    assert retried.status_code == 200, retried.text
    assert retried.headers["Idempotent-Replayed"] == "false"
    assert snapshot(engine, payment_id) != before
    assert stored_keys(engine, key) == 1
