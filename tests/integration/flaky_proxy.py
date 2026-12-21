"""A TCP proxy that loses the answer to chosen requests, for client retry tests.

Models what a live deploy did to scripts/demo.sh: the connection dropped and
the client got no HTTP answer at all. Two ways to drop a request whose
request line contains ``match``:

- ``forward=True``: send it to the server, read the server's whole answer,
  then close the client's connection without passing it on. The server DID
  the work; only the answer is lost. The dangerous case: a client that
  retries with a new Idempotency-Key would do the work twice.
- ``forward=False``: close without sending anything on (the server never
  sees it).

Every other request is forwarded untouched. One request per connection:
``Connection: close`` is added on the way in, so the server ends each answer
by closing, and an answer is everything read until EOF (curl, which this
serves, sends one request per connection anyway).
"""

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit

TIMEOUT_S = 30


@dataclass
class DropRule:
    match: str  # a substring of the request line, e.g. "/capture"
    times: int  # how many matching requests to drop (then forward the rest)
    forward: bool
    dropped: int = field(default=0)


def _read_request(conn: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(body) < length:
        chunk = conn.recv(65536)
        if not chunk:
            break
        body += chunk
    return head + b"\r\n\r\n" + body


def _with_connection_close(request: bytes) -> bytes:
    head, _, body = request.partition(b"\r\n\r\n")
    lines = [ln for ln in head.split(b"\r\n") if not ln.lower().startswith(b"connection:")]
    return b"\r\n".join([*lines, b"Connection: close"]) + b"\r\n\r\n" + body


def _upstream(host: str, port: int, request: bytes) -> bytes:
    with socket.create_connection((host, port), timeout=TIMEOUT_S) as up:
        up.sendall(_with_connection_close(request))
        answer = b""
        while chunk := up.recv(65536):
            answer += chunk
    return answer


@contextmanager
def flaky_proxy(upstream_url: str, rule: DropRule) -> Iterator[str]:
    """Yield the proxy's base URL; drop requests per ``rule``, forward the rest."""
    target = urlsplit(upstream_url)
    host, port = target.hostname or "127.0.0.1", target.port or 80
    lock = threading.Lock()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    listener.settimeout(0.2)
    stop = threading.Event()

    def handle(conn: socket.socket) -> None:
        with conn:
            conn.settimeout(TIMEOUT_S)
            request = _read_request(conn)
            if not request:
                return
            request_line = request.split(b"\r\n", 1)[0].decode("latin-1")
            with lock:
                drop = rule.match in request_line and rule.dropped < rule.times
                if drop:
                    rule.dropped += 1
            if drop:
                if rule.forward:
                    _upstream(host, port, request)  # the server does the work...
                return  # ...and the client gets nothing: closed with no answer
            conn.sendall(_upstream(host, port, request))

    def accept_loop() -> None:
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        stop.set()
        thread.join(TIMEOUT_S)
        listener.close()
