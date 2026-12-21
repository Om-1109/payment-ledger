"""A real uvicorn server in a background thread, plus a barrier-released "storm".

Shared by the concurrency tests (``test_concurrency.py``) and the concurrent
property test (``test_payments_concurrent_property.py``).

Why not ``TestClient``: it calls the app in-process, one request at a time, so
nothing really overlaps. Here each client thread has its own TCP connection
to a real server, so requests genuinely overlap inside uvicorn (sync
endpoints run on a 40-thread pool) and inside Postgres (the app's pool).
"""

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
import uvicorn

from ledger.config import Settings
from ledger.main import create_app

TIMEOUT_S = 30

Send = Callable[[httpx2.Client], httpx2.Response]


@dataclass(frozen=True)
class Reply:
    status: int
    content: bytes
    replayed: str | None  # the Idempotent-Replayed header, if any

    @property
    def code(self) -> str | None:
        if self.status < 400:
            return None
        return str(json.loads(self.content)["error"]["code"])

    def json(self) -> Any:
        return json.loads(self.content)


@contextmanager
def serve(
    database_url: str,
    *,
    pool_size: int,
    payment_lock_timeout_ms: int = 30_000,
    rate_limit: tuple[str, int, int] | None = None,
) -> Iterator[str]:
    """Run the app under uvicorn on a pre-bound socket (no port race); yield its URL.

    ``max_overflow=0`` so ``pool_size`` is the exact number of DB connections.

    ``payment_lock_timeout_ms`` defaults to 30 s, not the app's 2 s: 100
    requests queued on one payment row can take longer than 2 s in total on a
    slow runner, and the tests that use the default are about who wins a race,
    not about timeouts. The concurrent property test passes the real 2 s.

    ``rate_limit``: ``(redis_url, burst, refill_per_s)`` turns the limiter on
    (off by default: most tests here fire hundreds of requests per merchant).
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    limits = (
        {"rate_limit_enabled": False}
        if rate_limit is None
        else {
            "rate_limit_enabled": True,
            "redis_url": rate_limit[0],
            "rate_limit_burst": rate_limit[1],
            "rate_limit_refill_per_s": rate_limit[2],
        }
    )
    settings = Settings(
        database_url=database_url,
        db_pool_size=pool_size,
        db_max_overflow=0,
        payment_lock_timeout_ms=payment_lock_timeout_ms,
        **limits,
    )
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
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(TIMEOUT_S)
        sock.close()
        # Shutdown runs the app's lifespan exit, which disposes the engine
        # (closes the pool's DB connections). Fail loudly if it hung, rather
        # than leak up to pool_size connections into the next module.
        if thread.is_alive():
            raise RuntimeError(f"uvicorn did not stop within {TIMEOUT_S}s")


def storm(base_url: str, requests: list[Send]) -> list[Reply]:
    """Send all requests at once: one thread + one connection each, released by a barrier.

    Replies come back in the same order as ``requests``.
    """
    barrier = threading.Barrier(len(requests))

    def worker(send: Send) -> Reply:
        with httpx2.Client(base_url=base_url, timeout=TIMEOUT_S) as client:
            client.get("/health")  # open the TCP connection before the race starts
            barrier.wait(TIMEOUT_S)
            resp = send(client)
            return Reply(resp.status_code, resp.content, resp.headers.get("Idempotent-Replayed"))

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(worker, requests))
