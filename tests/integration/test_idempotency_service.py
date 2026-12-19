"""services/idempotency.py against real Postgres, including real concurrency.

The in-flight tests use two threads with their own sessions, so two real
transactions race on the same key exactly as two HTTP requests will.
threading.Event gates make the interleaving deterministic, not timing-based.
"""

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from ledger.db.session import make_session_factory
from ledger.models import IdempotencyKey, Payment
from ledger.services import payments
from ledger.services.errors import DomainError, NotFound
from ledger.services.idempotency import (
    IdempotencyKeyInProgress,
    IdempotencyKeyReused,
    IdempotentResult,
    InvalidIdempotencyKey,
    StoredResponse,
    request_hash,
    run_idempotent,
)
from tests.integration.conftest import create_account

HASH_A = request_hash("POST", "/v1/payments", {"amount_paise": 100})
HASH_B = request_hash("POST", "/v1/payments", {"amount_paise": 200})
OK = StoredResponse(201, {"result": "ok"})
WAIT_MS = 2000
GATE_TIMEOUT_S = 10  # only hit if a test is broken; keeps it from hanging forever


def render_error(exc: DomainError) -> StoredResponse:
    return StoredResponse(409 if exc.code != "not_found" else 404, {"error": exc.code})


class Counter:
    """An operation that counts how often it really ran."""

    def __init__(self, response: StoredResponse = OK) -> None:
        self.calls = 0
        self.response = response

    def __call__(self) -> StoredResponse:
        self.calls += 1
        return self.response


@pytest.fixture(scope="module")
def factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def merchant(client: TestClient) -> uuid.UUID:
    return create_account(client, "merchant")


@pytest.fixture
def key() -> str:
    return f"key-{uuid.uuid4()}"


@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(max_workers=4) as ex:
        yield ex


def call(
    factory: sessionmaker[Session],
    merchant: uuid.UUID,
    key: str,
    operation: Callable[[], StoredResponse],
    req_hash: str = HASH_A,
    wait_ms: int = WAIT_MS,
) -> IdempotentResult:
    """One 'request': its own session, one transaction, committed on success."""
    with factory() as session, session.begin():
        return run_idempotent(
            session,
            merchant_id=merchant,
            key=key,
            request_hash=req_hash,
            wait_ms=wait_ms,
            operation=operation,
            render_error=render_error,
        )


def call_in_session(
    factory: sessionmaker[Session],
    merchant: uuid.UUID,
    key: str,
    operation: Callable[[Session], StoredResponse],
) -> IdempotentResult:
    """Like ``call``, but the operation gets the request's session (to write rows)."""
    with factory() as session, session.begin():
        return run_idempotent(
            session,
            merchant_id=merchant,
            key=key,
            request_hash=HASH_A,
            wait_ms=WAIT_MS,
            operation=lambda: operation(session),
            render_error=render_error,
        )


def stored_row(engine: Engine, merchant: uuid.UUID, key: str) -> tuple[int | None, object]:
    with engine.connect() as conn:
        row = conn.execute(
            select(IdempotencyKey.status_code, IdempotencyKey.response_body).where(
                IdempotencyKey.merchant_id == merchant, IdempotencyKey.key == key
            )
        ).one_or_none()
    return (None, None) if row is None else (row[0], row[1])


# ------------------------------------------------------------- sequential


def test_first_call_runs_and_stores(
    factory: sessionmaker[Session], engine: Engine, merchant: uuid.UUID, key: str
) -> None:
    op = Counter()
    result = call(factory, merchant, key, op)

    assert result == IdempotentResult(OK, replayed=False)
    assert op.calls == 1
    assert stored_row(engine, merchant, key) == (201, {"result": "ok"})


def test_same_request_replays_without_running(
    factory: sessionmaker[Session], merchant: uuid.UUID, key: str
) -> None:
    op = Counter()
    first = call(factory, merchant, key, op)
    second = call(factory, merchant, key, op)
    third = call(factory, merchant, key, op)

    assert op.calls == 1
    assert second == third == IdempotentResult(first.response, replayed=True)


def test_different_request_same_key_is_422(
    factory: sessionmaker[Session], merchant: uuid.UUID, key: str
) -> None:
    op = Counter()
    call(factory, merchant, key, op)
    with pytest.raises(IdempotencyKeyReused):
        call(factory, merchant, key, op, req_hash=HASH_B)
    assert op.calls == 1


def test_keys_are_per_merchant(
    factory: sessionmaker[Session], client: TestClient, merchant: uuid.UUID, key: str
) -> None:
    other = create_account(client, "merchant")
    op = Counter()
    call(factory, merchant, key, op)
    assert call(factory, other, key, op).replayed is False
    assert op.calls == 2


def test_invalid_key_is_rejected_before_anything(
    factory: sessionmaker[Session], merchant: uuid.UUID
) -> None:
    op = Counter()
    with pytest.raises(InvalidIdempotencyKey):
        call(factory, merchant, "", op)
    assert op.calls == 0


def test_domain_error_is_stored_and_its_writes_undone(
    factory: sessionmaker[Session],
    engine: Engine,
    client: TestClient,
    merchant: uuid.UUID,
    key: str,
) -> None:
    """A deterministic failure is an answer: store it, replay it. Any rows the
    operation wrote before failing are rolled back to the savepoint."""
    customer = create_account(client)
    calls = 0

    def authorize_then_fail(session: Session) -> StoredResponse:
        nonlocal calls
        calls += 1
        payments.authorize(
            session, merchant_id=merchant, customer_id=customer, amount_paise=1_000, actor="t"
        )
        raise NotFound("payment not found")

    result = call_in_session(factory, merchant, key, authorize_then_fail)

    assert result.response == StoredResponse(404, {"error": "not_found"})
    with engine.connect() as conn:
        n = conn.scalar(
            select(func.count()).select_from(Payment).where(Payment.customer_id == customer)
        )
    assert n == 0  # the payment the operation created was rolled back
    assert stored_row(engine, merchant, key) == (404, {"error": "not_found"})

    replay = call(factory, merchant, key, Counter())
    assert replay == IdempotentResult(result.response, replayed=True)
    assert calls == 1


def test_unexpected_error_releases_the_key(
    factory: sessionmaker[Session], engine: Engine, merchant: uuid.UUID, key: str
) -> None:
    """A bug or DB error is not an answer: roll everything back, key included,
    so the client's retry really runs."""

    def boom() -> StoredResponse:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        call(factory, merchant, key, boom)
    assert stored_row(engine, merchant, key) == (None, None)

    op = Counter()
    assert call(factory, merchant, key, op).replayed is False
    assert op.calls == 1


def test_wait_limit_does_not_apply_after_the_claim(
    factory: sessionmaker[Session], merchant: uuid.UUID, key: str
) -> None:
    """The 2 s budget is for waiting on a duplicate, not on the payment row lock."""
    with factory() as session, session.begin():
        default = session.scalar(text("SHOW lock_timeout"))
    seen: list[str | None] = []

    def show(session: Session) -> StoredResponse:
        seen.append(session.scalar(text("SHOW lock_timeout")))
        return OK

    call_in_session(factory, merchant, key, show)
    assert seen == [default]


# ------------------------------------------------------------- concurrent


class Gated:
    """An operation that signals when it has started, then waits to be released.

    While it waits, its transaction holds the uncommitted key row.
    """

    def __init__(self, fail: bool = False) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.fail = fail

    def __call__(self) -> StoredResponse:
        self.started.set()
        assert self.release.wait(GATE_TIMEOUT_S), "test never released the gate"
        if self.fail:
            raise RuntimeError("first request crashed")
        return OK


def start_first(
    pool: ThreadPoolExecutor,
    factory: sessionmaker[Session],
    merchant: uuid.UUID,
    key: str,
    gate: Gated,
) -> Future[IdempotentResult]:
    fut = pool.submit(call, factory, merchant, key, gate)
    assert gate.started.wait(GATE_TIMEOUT_S), "first request never started"
    return fut


def test_in_flight_duplicate_gets_409_after_the_wait(
    factory: sessionmaker[Session], pool: ThreadPoolExecutor, merchant: uuid.UUID, key: str
) -> None:
    gate = Gated()
    first = start_first(pool, factory, merchant, key, gate)

    op = Counter()
    t0 = time.monotonic()
    with pytest.raises(IdempotencyKeyInProgress):
        call(factory, merchant, key, op, wait_ms=300)
    waited = time.monotonic() - t0

    assert op.calls == 0
    assert waited >= 0.25  # it really waited for the first request...
    assert waited < 3  # ...but not forever

    gate.release.set()
    assert first.result(GATE_TIMEOUT_S).replayed is False
    # Once the first one has committed, the same retry gets the stored response.
    assert call(factory, merchant, key, op) == IdempotentResult(OK, replayed=True)


def test_in_flight_duplicate_waits_then_replays(
    factory: sessionmaker[Session], pool: ThreadPoolExecutor, merchant: uuid.UUID, key: str
) -> None:
    """Option A's normal case: the duplicate blocks, then returns the stored response."""
    gate = Gated()
    first = start_first(pool, factory, merchant, key, gate)

    op = Counter()
    second = pool.submit(call, factory, merchant, key, op)
    time.sleep(0.2)
    assert not second.done()  # blocked on the unique index, not running or failing

    gate.release.set()
    assert first.result(GATE_TIMEOUT_S) == IdempotentResult(OK, replayed=False)
    assert second.result(GATE_TIMEOUT_S) == IdempotentResult(OK, replayed=True)
    assert op.calls == 0


def test_if_first_crashes_the_waiting_duplicate_takes_over(
    factory: sessionmaker[Session], pool: ThreadPoolExecutor, merchant: uuid.UUID, key: str
) -> None:
    """No stuck keys: the crashed request's row vanishes with its rollback."""
    gate = Gated(fail=True)
    first = start_first(pool, factory, merchant, key, gate)

    op = Counter()
    second = pool.submit(call, factory, merchant, key, op)
    time.sleep(0.2)
    assert not second.done()

    gate.release.set()
    with pytest.raises(RuntimeError, match="first request crashed"):
        first.result(GATE_TIMEOUT_S)
    assert second.result(GATE_TIMEOUT_S) == IdempotentResult(OK, replayed=False)
    assert op.calls == 1


def test_in_flight_different_body_is_422_after_first_commits(
    factory: sessionmaker[Session], pool: ThreadPoolExecutor, merchant: uuid.UUID, key: str
) -> None:
    gate = Gated()
    first = start_first(pool, factory, merchant, key, gate)

    second = pool.submit(call, factory, merchant, key, Counter(), HASH_B)
    time.sleep(0.2)
    gate.release.set()
    first.result(GATE_TIMEOUT_S)
    with pytest.raises(IdempotencyKeyReused):
        second.result(GATE_TIMEOUT_S)
