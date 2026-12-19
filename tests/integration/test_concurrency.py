"""Real concurrency against a running server: the "never double-charge" proof.

Setup:
- A real uvicorn server runs the real app in a background thread, on its
  own socket, talking to the Testcontainers Postgres.
- 100 client threads, each with its own HTTP connection, wait at a
  threading.Barrier and are released together, so the requests genuinely
  overlap inside the server (uvicorn runs sync endpoints on a thread pool of
  40) and inside Postgres (pool of 20 connections).
- After the storm we check the *database*, not just the responses: payment
  rows, ledger entries, audit rows and idempotency keys.
"""

import json
import socket
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
import uvicorn
from sqlalchemy import Engine, func, select

from ledger.config import Settings
from ledger.main import create_app
from ledger.models import AuditLog, IdempotencyKey, LedgerEntry, Payment

N = 100
AMOUNT = 50_000
TIMEOUT_S = 30


@dataclass(frozen=True)
class Reply:
    status: int
    content: bytes
    replayed: str | None

    @property
    def code(self) -> str | None:
        if self.status < 400:
            return None
        return str(json.loads(self.content)["error"]["code"])

    def json(self) -> Any:
        return json.loads(self.content)


@pytest.fixture(scope="module")
def base_url(database_url: str) -> Iterator[str]:
    """Start uvicorn in a thread on a pre-bound socket (no port race)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    settings = Settings(database_url=database_url, db_pool_size=20, db_max_overflow=0)
    config = uvicorn.Config(
        create_app(settings),
        log_level="warning",
        lifespan="on",
        ws="none",  # no websocket libraries needed
        timeout_graceful_shutdown=5,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()

    deadline = time.monotonic() + TIMEOUT_S
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"

    server.should_exit = True
    thread.join(TIMEOUT_S)
    sock.close()


@pytest.fixture(scope="module")
def http(base_url: str) -> Iterator[httpx2.Client]:
    """For sequential setup calls only (the storm uses one client per thread)."""
    with httpx2.Client(base_url=base_url, timeout=TIMEOUT_S) as c:
        yield c


def storm(base_url: str, requests: list[Callable[[httpx2.Client], httpx2.Response]]) -> list[Reply]:
    """Send all requests at once: one thread + one connection each, released by a barrier."""
    barrier = threading.Barrier(len(requests))

    def worker(send: Callable[[httpx2.Client], httpx2.Response]) -> Reply:
        with httpx2.Client(base_url=base_url, timeout=TIMEOUT_S) as client:
            client.get("/health")  # open the TCP connection before the race starts
            barrier.wait(TIMEOUT_S)
            resp = send(client)
            return Reply(resp.status_code, resp.content, resp.headers.get("Idempotent-Replayed"))

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(worker, requests))


# ------------------------------------------------------------- setup helpers


def account(http: httpx2.Client, owner_type: str) -> str:
    resp = http.post("/v1/accounts", json={"owner_type": owner_type})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def key() -> str:
    return f"key-{uuid.uuid4()}"


@dataclass(frozen=True)
class Parties:
    merchant: str
    customer: str


@pytest.fixture
def parties(http: httpx2.Client) -> Parties:
    return Parties(account(http, "merchant"), account(http, "customer"))


def authorize_body(p: Parties, amount: int = AMOUNT) -> dict[str, Any]:
    return {"merchant_id": p.merchant, "customer_id": p.customer, "amount_paise": amount}


def authorized(http: httpx2.Client, p: Parties) -> str:
    resp = http.post("/v1/payments", json=authorize_body(p), headers={"Idempotency-Key": key()})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def captured(http: httpx2.Client, p: Parties) -> str:
    pid = authorized(http, p)
    resp = http.post(
        f"/v1/payments/{pid}/capture",
        json={"merchant_id": p.merchant},
        headers={"Idempotency-Key": key()},
    )
    assert resp.status_code == 200, resp.text
    return pid


def post(
    path: str, body: dict[str, Any], idem_key: str
) -> Callable[[httpx2.Client], httpx2.Response]:
    return lambda c: c.post(path, json=body, headers={"Idempotency-Key": idem_key})


# ------------------------------------------------------------- DB checks


def scalar(engine: Engine, stmt: Any) -> Any:
    with engine.connect() as conn:
        return conn.scalar(stmt)


def entries_of(engine: Engine, pid: str) -> list[tuple[str, int, str]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(LedgerEntry.account_id, LedgerEntry.amount_paise, LedgerEntry.kind).where(
                LedgerEntry.payment_id == uuid.UUID(pid)
            )
        ).all()
    return [(str(r[0]), r[1], r[2]) for r in rows]


def audit_moves(engine: Engine, pid: str) -> list[tuple[str | None, str]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(AuditLog.from_status, AuditLog.to_status)
            .where(AuditLog.payment_id == uuid.UUID(pid))
            .order_by(AuditLog.at, AuditLog.id)
        ).all()
    return [(r[0], r[1]) for r in rows]


# ============================================================== the tests


def test_100_parallel_authorizes_same_key_create_exactly_one_payment(
    base_url: str, engine: Engine, parties: Parties
) -> None:
    idem_key = key()
    replies = storm(base_url, [post("/v1/payments", authorize_body(parties), idem_key)] * N)

    # 100 identical responses: same status, same bytes.
    assert Counter(r.status for r in replies) == {201: N}
    assert len({r.content for r in replies}) == 1
    # Exactly one request did the work; 99 were replays.
    assert Counter(r.replayed for r in replies) == {"false": 1, "true": N - 1}

    # The database agrees: one payment, one audit row, one key row.
    customer = uuid.UUID(parties.customer)
    assert scalar(engine, select(func.count()).where(Payment.customer_id == customer)) == 1
    pid = str(replies[0].json()["id"])
    assert audit_moves(engine, pid) == [(None, "authorized")]
    assert scalar(engine, select(func.count()).where(IdempotencyKey.key == idem_key)) == 1
    # Authorize posts no ledger entries (ADR 0003), so there is nothing to double.
    assert entries_of(engine, pid) == []


def test_100_parallel_captures_same_key_post_exactly_one_set_of_entries(
    base_url: str, http: httpx2.Client, engine: Engine, parties: Parties
) -> None:
    """The same storm on the endpoint that actually moves money."""
    pid = authorized(http, parties)
    idem_key = key()
    path = f"/v1/payments/{pid}/capture"
    replies = storm(base_url, [post(path, {"merchant_id": parties.merchant}, idem_key)] * N)

    assert Counter(r.status for r in replies) == {200: N}
    assert len({r.content for r in replies}) == 1
    assert Counter(r.replayed for r in replies) == {"false": 1, "true": N - 1}

    assert sorted(entries_of(engine, pid)) == sorted(
        [(parties.customer, -AMOUNT, "capture"), (parties.merchant, AMOUNT, "capture")]
    )
    assert audit_moves(engine, pid) == [(None, "authorized"), ("authorized", "captured")]


def test_100_parallel_captures_different_keys_exactly_one_succeeds(
    base_url: str, http: httpx2.Client, engine: Engine, parties: Parties
) -> None:
    """Different keys = 100 *different* requests. Idempotency can't help here;
    the payment row lock (SELECT ... FOR UPDATE) + state machine must."""
    pid = authorized(http, parties)
    path = f"/v1/payments/{pid}/capture"
    replies = storm(
        base_url, [post(path, {"merchant_id": parties.merchant}, key()) for _ in range(N)]
    )

    assert Counter(r.status for r in replies) == {200: 1, 409: N - 1}
    assert Counter(r.code for r in replies if r.status == 409) == {"invalid_transition": N - 1}
    assert len(entries_of(engine, pid)) == 2  # one capture, never two
    assert audit_moves(engine, pid) == [(None, "authorized"), ("authorized", "captured")]


def test_parallel_capture_and_void_exactly_one_wins(
    base_url: str, http: httpx2.Client, engine: Engine, parties: Parties
) -> None:
    pid = authorized(http, parties)
    body = {"merchant_id": parties.merchant}
    requests = [
        post(f"/v1/payments/{pid}/{'capture' if i % 2 else 'void'}", body, key()) for i in range(N)
    ]
    replies = storm(base_url, requests)

    assert Counter(r.status for r in replies) == {200: 1, 409: N - 1}
    moves = audit_moves(engine, pid)
    assert len(moves) == 2
    winner = moves[1][1]
    assert winner in ("captured", "voided")
    assert len(entries_of(engine, pid)) == (2 if winner == "captured" else 0)


@pytest.mark.parametrize(
    ("each", "expected_ok", "final_status"),
    [
        (1_000, 50, "refunded"),  # 50 x 1,000 = 50,000 exactly
        (700, 71, "partially_refunded"),  # 71 x 700 = 49,700; the 300 left fits no refund
    ],
)
def test_parallel_partial_refunds_never_exceed_the_captured_amount(
    base_url: str,
    http: httpx2.Client,
    engine: Engine,
    parties: Parties,
    each: int,
    expected_ok: int,
    final_status: str,
) -> None:
    pid = captured(http, parties)
    path = f"/v1/payments/{pid}/refund"
    body = {"merchant_id": parties.merchant, "amount_paise": each}
    replies = storm(base_url, [post(path, body, key()) for _ in range(N)])

    ok = [r for r in replies if r.status == 200]
    assert len(ok) == expected_ok
    # Rejections: 422 while some amount is left but too little, 409 once fully refunded.
    rejected = Counter(r.code for r in replies if r.status != 200)
    assert set(rejected) <= {"refund_exceeds_available", "invalid_transition"}
    assert sum(rejected.values()) == N - expected_ok

    with engine.connect() as conn:
        status, refunded = conn.execute(
            select(Payment.status, Payment.refunded_paise).where(Payment.id == uuid.UUID(pid))
        ).one()
    assert refunded == expected_ok * each <= AMOUNT
    assert status == final_status

    entries = entries_of(engine, pid)
    refund_legs = [amt for acct, amt, kind in entries if kind == "refund"]
    assert len(refund_legs) == 2 * expected_ok
    assert sum(amt for amt in refund_legs if amt > 0) == refunded  # ledger agrees with the row
    assert sum(amt for _, amt, _ in entries) == 0  # and still balances
    # One audit row per successful refund, nothing for the rejected ones.
    assert len(audit_moves(engine, pid)) == 2 + expected_ok
