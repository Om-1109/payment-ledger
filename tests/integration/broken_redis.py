"""Stand-ins for a Redis that is down, for the fail-fast and fail-open tests.

- ``dead_redis_url()``: nothing listens there, so connecting is refused at once.
- ``SilentServer``: accepts TCP connections and never answers, like a hung
  Redis. Only the client's timeouts get it unstuck.
"""

import socket
import threading


def dead_redis_url() -> str:
    """A Redis URL on a port nothing listens on (found, then freed)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"redis://127.0.0.1:{port}/0"


class SilentServer:
    """Accepts TCP connections and never answers: a hung Redis. Counts connections."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self.held: list[socket.socket] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            self.connections += 1
            self.held.append(conn)  # keep it open, say nothing

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)
        for conn in self.held:
            conn.close()
        self.sock.close()

    @property
    def url(self) -> str:
        return f"redis://127.0.0.1:{self.port}/0"
