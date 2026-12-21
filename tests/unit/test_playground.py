"""The browser playground's route: the page, its assets and their headers.

Needs no database or Redis: these routes touch neither. The page's
behaviour in a browser is checked by hand (there is no JS test runner, by
design: no build step); this checks what the server promises.
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from ledger.api.playground import KEY_SLOT
from ledger.config import Settings
from ledger.main import create_app

DEMO_KEY = "sk_demo_" + "x" * 32
ASSETS = ["/playground", "/playground/app.js", "/playground/app.css"]


def make_client(demo_api_key: str | None) -> TestClient:
    return TestClient(
        create_app(
            Settings(
                database_url="postgresql+psycopg://u:p@unused/db",
                rate_limit_enabled=False,
                demo_api_key=None if demo_api_key is None else SecretStr(demo_api_key),
            )
        )
    )


@pytest.fixture
def client() -> Iterator[TestClient]:
    with make_client(DEMO_KEY) as c:
        yield c


def test_the_page_is_html_with_the_demo_key_in_its_meta_tag(client: TestClient) -> None:
    resp = client.get("/playground")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/html; charset=utf-8"
    assert f'<meta name="demo-api-key" content="{DEMO_KEY}">' in resp.text
    assert KEY_SLOT not in resp.text


@pytest.mark.parametrize("unset", [None, ""])
def test_without_a_key_the_page_still_loads_with_an_empty_key(unset: str | None) -> None:
    """The JS reads the empty key as "demo not configured" and calls nothing."""
    with make_client(unset) as c:
        resp = c.get("/playground")
    assert resp.status_code == 200
    assert '<meta name="demo-api-key" content="">' in resp.text


def test_the_key_is_html_escaped() -> None:
    with make_client('a"><script>x</script>') as c:
        text = c.get("/playground").text
    assert "<script>x" not in text
    assert 'content="a&quot;&gt;&lt;script&gt;x&lt;/script&gt;"' in text


@pytest.mark.parametrize(
    ("path", "content_type"),
    [
        ("/playground/app.js", "text/javascript; charset=utf-8"),
        ("/playground/app.css", "text/css; charset=utf-8"),
    ],
)
def test_the_assets_are_served_with_their_types(
    client: TestClient, path: str, content_type: str
) -> None:
    resp = client.get(path)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == content_type
    assert resp.content  # not empty


@pytest.mark.parametrize("path", ASSETS)
def test_every_playground_response_has_the_security_headers(client: TestClient, path: str) -> None:
    headers = client.get(path).headers
    csp = headers["content-security-policy"]
    assert "script-src 'self'" in csp  # no inline script can run
    assert "connect-src 'self'" in csp  # the page can only call this API
    assert "frame-ancestors 'none'" in csp
    assert "unsafe" not in csp
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"


def test_caching(client: TestClient) -> None:
    """The page is never cached (a rotated key must not linger); assets revalidate."""
    assert client.get("/playground").headers["cache-control"] == "no-store"
    assert client.get("/playground/app.js").headers["cache-control"] == "no-cache"


def test_the_page_has_no_inline_script_or_style(client: TestClient) -> None:
    """The CSP would block them, so the page would silently break."""
    text = client.get("/playground").text
    assert "<style" not in text
    assert " style=" not in text
    assert "<script>" not in text  # only <script src=...>


@pytest.mark.parametrize("path", ASSETS)
def test_head_answers_like_get_without_a_body(client: TestClient, path: str) -> None:
    resp = client.head(path)
    assert resp.status_code == 200
    assert resp.content == b""


def test_the_playground_is_not_in_the_api_schema(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert not [p for p in paths if p.startswith("/playground")]


def test_the_playground_needs_no_api_key(client: TestClient) -> None:
    # No Authorization header sent: still 200 (it isn't on a /v1 router).
    assert client.get("/playground").status_code == 200
