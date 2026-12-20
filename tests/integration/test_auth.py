"""Bearer API-key authentication on every /v1 endpoint (ADR 0004, Week 3 step 6)."""

import uuid

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from ledger.models import IdempotencyKey
from ledger.services import api_keys
from tests.integration.conftest import Merchant, create_customer, create_merchant

PUBLIC_PATHS = {"/health", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


@pytest.fixture
def merchant(engine: Engine) -> Merchant:
    return create_merchant(engine)


def assert_401(resp: Response, challenge: str) -> None:
    assert resp.status_code == 401, resp.text
    assert resp.headers["WWW-Authenticate"] == challenge
    assert resp.json()["error"]["code"] == "unauthenticated"
    assert set(resp.json()["error"]) == {"code", "message"}  # our one error shape


def balance(client: TestClient, merchant: Merchant, headers: dict[str, str]) -> Response:
    return client.get(f"/v1/accounts/{merchant.id}/balance", headers=headers)


# ------------------------------------------------------------------ the 401s

CHALLENGE_NO_CREDENTIALS = "Bearer"
CHALLENGE_INVALID = 'Bearer error="invalid_token"'


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic dXNlcjpwYXNz"}, {"Authorization": "Bearer"}],
    ids=["missing", "basic-scheme", "bearer-without-token"],
)
def test_no_usable_credentials(
    client: TestClient, merchant: Merchant, headers: dict[str, str]
) -> None:
    assert_401(balance(client, merchant, headers), CHALLENGE_NO_CREDENTIALS)


@pytest.mark.parametrize(
    "token",
    ["garbage", "sk_" + "a" * 43, api_keys.generate_key().plaintext],
    ids=["malformed", "well-formed-unknown", "valid-format-never-issued"],
)
def test_wrong_key(client: TestClient, merchant: Merchant, token: str) -> None:
    resp = balance(client, merchant, {"Authorization": f"Bearer {token}"})
    assert_401(resp, CHALLENGE_INVALID)


def test_wrong_keys_all_get_the_same_answer(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    """Unknown and revoked keys are indistinguishable from outside."""
    unknown = balance(client, merchant, {"Authorization": "Bearer sk_" + "a" * 43})
    with Session(engine) as session, session.begin():
        api_keys.revoke_key(session, merchant.key_id)
    revoked = balance(client, merchant, merchant.headers)
    assert (unknown.status_code, unknown.content, unknown.headers["WWW-Authenticate"]) == (
        revoked.status_code,
        revoked.content,
        revoked.headers["WWW-Authenticate"],
    )


def test_scheme_is_case_insensitive(client: TestClient, merchant: Merchant) -> None:
    """RFC 7235: the auth scheme name is case-insensitive."""
    resp = balance(client, merchant, {"Authorization": f"bearer {merchant.api_key}"})
    assert resp.status_code == 200


def test_auth_runs_before_body_validation(client: TestClient) -> None:
    """No key + a broken body = 401, not 422: strangers learn nothing about the API."""
    resp = client.post("/v1/payments", json={"nonsense": True})
    assert_401(resp, CHALLENGE_NO_CREDENTIALS)


# ------------------------------------------------------------------ revocation


def test_revoking_takes_effect_on_the_next_request(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    assert balance(client, merchant, merchant.headers).status_code == 200

    with Session(engine) as session, session.begin():
        api_keys.revoke_key(session, merchant.key_id)

    assert_401(balance(client, merchant, merchant.headers), CHALLENGE_INVALID)


def test_other_keys_of_the_merchant_keep_working(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    with Session(engine) as session, session.begin():
        spare = api_keys.create_key(session, merchant.id)
        api_keys.revoke_key(session, merchant.key_id)
    resp = balance(client, merchant, {"Authorization": f"Bearer {spare.plaintext}"})
    assert resp.status_code == 200


# ------------------------------------------------------------------ idempotency


def test_a_401_does_not_use_up_the_idempotency_key(
    client: TestClient, engine: Engine, merchant: Merchant
) -> None:
    """Auth runs before the key is claimed, so a 401 is never stored. Retrying
    the same key with a valid API key runs the request for real."""
    customer = create_customer(client, merchant)
    body = {"customer_id": str(customer), "amount_paise": 100}
    key = f"key-{uuid.uuid4()}"

    denied = client.post(
        "/v1/payments",
        json=body,
        headers={"Authorization": "Bearer sk_" + "b" * 43, "Idempotency-Key": key},
    )
    assert_401(denied, CHALLENGE_INVALID)
    with engine.connect() as conn:
        stored = conn.scalar(
            select(func.count()).select_from(IdempotencyKey).where(IdempotencyKey.key == key)
        )
    assert stored == 0

    ok = client.post(
        "/v1/payments", json=body, headers={**merchant.headers, "Idempotency-Key": key}
    )
    assert ok.status_code == 201
    assert ok.headers["Idempotent-Replayed"] == "false"


# ------------------------------------------------------------------ the guard


def protected_routes(client: TestClient) -> list[tuple[str, str]]:
    """Every (method, path) in the OpenAPI schema, minus the public ones.

    The schema is the public list of endpoints. (``app.routes`` isn't flat in
    this FastAPI version: included routers sit in private wrapper objects.)
    """
    paths: dict[str, dict[str, object]] = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    return sorted(
        (method.upper(), path)
        for path, operations in paths.items()
        if path not in PUBLIC_PATHS
        for method in operations
    )


def test_every_route_except_health_requires_a_key(client: TestClient) -> None:
    """Walks the app's routes, so an endpoint added later without auth fails here.

    Path parameters get a random UUID. With no key, every route must answer 401
    before it looks at the path, the body or the database.
    """
    routes = protected_routes(client)
    assert len(routes) == 7, routes  # if this changes, check the new route on purpose

    for method, path in routes:
        url = path.replace("{payment_id}", str(uuid.uuid4())).replace(
            "{account_id}", str(uuid.uuid4())
        )
        assert "{" not in url, f"unhandled path parameter in {path}"
        for headers, challenge in (
            ({}, CHALLENGE_NO_CREDENTIALS),
            ({"Authorization": "Bearer sk_" + "c" * 43}, CHALLENGE_INVALID),
        ):
            resp = client.request(method, url, headers=headers)
            assert resp.status_code == 401, f"{method} {path} answered {resp.status_code}"
            assert resp.headers["WWW-Authenticate"] == challenge, f"{method} {path}"


def test_health_stays_public(client: TestClient) -> None:
    assert client.get("/health").status_code == 200
