"""The live demo's front door: the bare URL must land on the playground.

Recruiters click the README's live link, which is the bare URL. In 1.0.0 it
went to /docs (before that, a 404); since 1.1.0 it goes to the guided
playground, which links to /docs. Checked with a **production** config, so
turning the playground or the docs off in production fails here.
Needs no database or Redis: none of these routes touches them.
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from ledger.config import Settings
from ledger.main import create_app


@pytest.fixture
def client() -> Iterator[TestClient]:
    settings = Settings(
        database_url="postgresql+psycopg://u:p@unused/db",
        environment="production",
        metrics_token=SecretStr("t" * 32),  # production refuses to start without one
        rate_limit_enabled=False,
    )
    with TestClient(create_app(settings)) as c:
        yield c


def test_the_bare_url_redirects_to_the_playground(client: TestClient) -> None:
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 307  # temporary: browsers don't cache it
    assert resp.headers["location"] == "/playground"


def test_head_on_the_bare_url_redirects_too(client: TestClient) -> None:
    """Uptime monitors and link checkers send HEAD (it was a 405)."""
    resp = client.head("/", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/playground"


def test_following_it_shows_the_playground(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.url.path == "/playground"
    assert "text/html" in resp.headers["content-type"]
    assert 'src="/playground/app.js"' in resp.text  # the page, not an error body


def test_the_playground_links_to_the_docs_and_the_source(client: TestClient) -> None:
    text = client.get("/playground").text
    assert 'href="/docs"' in text
    assert 'href="https://github.com/' in text


def test_the_interactive_docs_are_served_in_production(client: TestClient) -> None:
    resp = client.get("/docs")
    assert resp.status_code == 200
    assert "swagger-ui" in resp.text  # FastAPI's docs page, not an error body


def test_the_openapi_schema_is_served_in_production(client: TestClient) -> None:
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    schema = resp.json()
    assert schema["info"]["title"] == "payment-ledger"
    assert "/v1/payments" in schema["paths"]


def test_the_redirect_is_not_an_api_endpoint(client: TestClient) -> None:
    """Kept out of the schema, so the docs list only the real API."""
    assert "/" not in client.get("/openapi.json").json()["paths"]
