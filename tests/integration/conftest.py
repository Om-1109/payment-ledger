"""Integration fixtures: one real Postgres 16 container per test session.

Isolation strategy: every test creates its own accounts and payment ids
(fresh UUIDs) and only asserts on those, so tests never see each other's data.
We deliberately do NOT wrap each test in a rolled-back transaction: the
sum-to-zero rule is a deferred trigger that only runs on a real COMMIT, and the
ledger is append-only, so rollback-based isolation would silently skip the very
behaviour we need to prove.
"""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx2
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, insert
from sqlalchemy.orm import Session
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from ledger.config import Settings
from ledger.main import create_app
from ledger.models import Account, EntryKind, LedgerEntry, OwnerType, Payment
from ledger.services.api_keys import create_merchant_with_key
from ledger.services.state_machine import PaymentStatus

REPO_ROOT = Path(__file__).resolve().parents[2]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark everything under tests/integration as `integration`."""
    here = Path(__file__).parent
    for item in items:
        if here in item.path.parents:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    with PostgresContainer("postgres:16-alpine", driver="psycopg") as pg:
        url = pg.get_connection_url()
        # Build the schema with the real migrations, exactly as production does.
        cfg = Config(str(REPO_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")
        yield url


# redis:7 is what docker-compose runs; valkey:8 is what the deploy runs
# (Render Key Value, ADR 0007: "a fork of Redis version 7.2.4"). Every test
# that asks for a Redis runs on both, so the Lua script and Redis TIME are
# proven on the deploy's server, not assumed.
REDIS_IMAGES = {"redis7": "redis:7-alpine", "valkey8": "valkey/valkey:8-alpine"}


@pytest.fixture(scope="session", params=list(REDIS_IMAGES.values()), ids=list(REDIS_IMAGES))
def redis_url(request: pytest.FixtureRequest) -> Iterator[str]:
    """A throwaway Redis-compatible server, started only if a test asks."""
    image: str = request.param
    with RedisContainer(image) as container:
        host = container.get_container_host_ip()
        yield f"redis://{host}:{container.get_exposed_port(6379)}/0"


@pytest.fixture(scope="session")
def engine(database_url: str) -> Iterator[Engine]:
    eng = create_engine(database_url)
    yield eng
    eng.dispose()


@pytest.fixture
def client(database_url: str) -> Iterator[TestClient]:
    # Rate limiting off: tests don't depend on a Redis at localhost:6379, and
    # never hit 429s. The rate-limit tests turn it on (test_rate_limit_api.py).
    app = create_app(Settings(database_url=database_url, rate_limit_enabled=False))
    with TestClient(app) as c:  # `with` runs the lifespan (engine setup/teardown)
        yield c


@dataclass(frozen=True, slots=True)
class Merchant:
    """A merchant account and one active API key for it."""

    id: uuid.UUID
    api_key: str = field(repr=False)  # a secret: keep it out of failure output
    key_id: uuid.UUID

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    @property
    def actor(self) -> str:
        """What the audit log records for this merchant's requests."""
        return f"api_key:{self.key_id}"


def create_merchant(engine: Engine) -> Merchant:
    """A new merchant + key, the way the admin CLI makes them (the API can't)."""
    with Session(engine) as session, session.begin():
        issued = create_merchant_with_key(session)
    return Merchant(issued.merchant_id, issued.plaintext, issued.key_id)


def create_customer(client: httpx2.Client, merchant: Merchant) -> uuid.UUID:
    """A new customer account, through the API, as ``merchant``."""
    resp = client.post("/v1/accounts", json={}, headers=merchant.headers)
    assert resp.status_code == 201, resp.text
    return uuid.UUID(resp.json()["id"])


def insert_account(engine: Engine, owner_type: str = "customer") -> uuid.UUID:
    """Insert an accounts row directly (bypassing the API and auth) and return its id.

    For tests about the schema or the services, not the HTTP layer.
    """
    with engine.begin() as conn:
        account_id: uuid.UUID = conn.execute(
            insert(Account)
            .values(owner_type=OwnerType(owner_type), currency="INR")
            .returning(Account.id)
        ).scalar_one()
    return account_id


def insert_payment(
    engine: Engine,
    merchant_id: uuid.UUID,
    customer_id: uuid.UUID,
    amount_paise: int = 10_000,
    status: PaymentStatus = PaymentStatus.CAPTURED,
    refunded_paise: int = 0,
) -> uuid.UUID:
    """Insert a payments row directly (bypassing the API) and return its id."""
    with engine.begin() as conn:
        payment_id: uuid.UUID = conn.execute(
            insert(Payment)
            .values(
                merchant_id=merchant_id,
                customer_id=customer_id,
                amount_paise=amount_paise,
                status=status,
                refunded_paise=refunded_paise,
            )
            .returning(Payment.id)
        ).scalar_one()
    return payment_id


def post_entries(
    engine: Engine,
    payment_id: uuid.UUID,
    legs: list[tuple[uuid.UUID, int]],
    kind: EntryKind = EntryKind.CAPTURE,
) -> None:
    """Insert ledger legs for one payment in one committed transaction."""
    with engine.begin() as conn:
        conn.execute(
            insert(LedgerEntry),
            [
                {"payment_id": payment_id, "account_id": acct, "amount_paise": amt, "kind": kind}
                for acct, amt in legs
            ],
        )
