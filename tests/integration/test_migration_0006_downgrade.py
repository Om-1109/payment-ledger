"""Migration 0006's downgrade refuses while any merchant has its own limit.

Dropping merchant_rate_limits would silently put the public demo's
published key back on the global default (ADR 0008). Runs the real
migrations on a throwaway database of its own (same container), so the
session's shared database is never downgraded under other tests.
"""

import uuid
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, make_url, text

from tests.integration.conftest import REPO_ROOT


@pytest.fixture
def scratch_url(database_url: str) -> Iterator[str]:
    """A fresh database in the session's Postgres, migrated to head, dropped after."""
    name = f"downgrade_{uuid.uuid4().hex}"
    admin = create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(database_url).set(database=name).render_as_string(hide_password=False)
    command.upgrade(alembic_config(url), "head")
    try:
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


def alembic_config(url: str) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def state(url: str) -> tuple[str, bool, int | None]:
    """(alembic revision, does the table exist, how many overrides)."""
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            revision = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            exists = inspect(conn).has_table("merchant_rate_limits")
            count = (
                conn.execute(text("SELECT count(*) FROM merchant_rate_limits")).scalar_one()
                if exists
                else None
            )
    finally:
        engine.dispose()
    return revision, exists, count


def run_sql(url: str, sql: str) -> None:
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text(sql))
    finally:
        engine.dispose()


def test_downgrade_refuses_while_a_merchant_has_its_own_limit(scratch_url: str) -> None:
    run_sql(
        scratch_url,
        "WITH m AS (INSERT INTO accounts (owner_type, currency) VALUES ('merchant', 'INR')"
        " RETURNING id) INSERT INTO merchant_rate_limits (merchant_id, burst, refill_per_min)"
        " SELECT id, 10, 6 FROM m",
    )
    with pytest.raises(RuntimeError, match="refusing to downgrade 0006: 1 merchant"):
        command.downgrade(alembic_config(scratch_url), "0005")
    # Nothing changed: still at 0006, the table and the override are intact.
    assert state(scratch_url) == ("0006", True, 1)


def test_downgrade_works_once_the_overrides_are_cleared(scratch_url: str) -> None:
    run_sql(
        scratch_url,
        "WITH m AS (INSERT INTO accounts (owner_type, currency) VALUES ('merchant', 'INR')"
        " RETURNING id) INSERT INTO merchant_rate_limits (merchant_id, burst, refill_per_min)"
        " SELECT id, 10, 6 FROM m",
    )
    run_sql(scratch_url, "DELETE FROM merchant_rate_limits")  # what clear-rate-limit does
    command.downgrade(alembic_config(scratch_url), "0005")
    assert state(scratch_url) == ("0005", False, None)
    command.upgrade(alembic_config(scratch_url), "head")  # and forward again
    assert state(scratch_url) == ("0006", True, 0)
