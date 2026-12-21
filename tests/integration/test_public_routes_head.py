"""HEAD on the public routes (/ and /health), against a real uvicorn.

Uptime monitors and link checkers send HEAD; without these routes it was a
405. A raw socket, not an HTTP client: clients drop a HEAD body themselves,
so only the bytes on the wire show that the server sends none.
"""

import json
import socket
from urllib.parse import urlsplit

from tests.integration.live_server import serve


def raw(base_url: str, method: str, path: str) -> tuple[str, dict[str, str], bytes]:
    """Send one request with Connection: close; return (status line, headers, body)."""
    host_port = urlsplit(base_url).netloc
    host, port = host_port.split(":")
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        sock.sendall(
            f"{method} {path} HTTP/1.1\r\nHost: {host_port}\r\nConnection: close\r\n\r\n".encode()
        )
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    status, *lines = head.decode("latin-1").split("\r\n")
    headers = {k.strip().lower(): v.strip() for k, v in (line.split(":", 1) for line in lines)}
    return status, headers, body


def test_head_health_sends_the_status_and_headers_but_no_body(database_url: str) -> None:
    with serve(database_url, pool_size=2) as url:
        get_status, _, get_body = raw(url, "GET", "/health")
        head_status, head_headers, head_body = raw(url, "HEAD", "/health")
    assert get_status.endswith("200 OK") and get_body  # control: GET has a body
    assert head_status.endswith("200 OK")
    assert head_headers["content-type"] == "application/json"
    assert head_body == b""


def test_head_root_redirects_to_the_playground_with_no_body(database_url: str) -> None:
    with serve(database_url, pool_size=2) as url:
        status, headers, body = raw(url, "HEAD", "/")
    assert status.endswith("307 Temporary Redirect")
    assert headers["location"] == "/playground"
    assert body == b""


def test_head_routes_are_not_listed_in_the_api_docs(database_url: str) -> None:
    with serve(database_url, pool_size=2) as url:
        _, _, body = raw(url, "GET", "/openapi.json")
    paths = json.loads(body)["paths"]
    assert set(paths["/health"]) == {"get"}
    assert "/" not in paths
