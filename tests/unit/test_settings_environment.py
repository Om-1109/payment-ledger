"""ENVIRONMENT=production guards, and TLS Redis URLs (pure; no network).

Settings are built with ``_env_file=None`` and a clean environment, so a
developer's own .env (which may set METRICS_TOKEN) can't change the result.
"""

from typing import Any

import pytest
import redis
from pydantic import ValidationError

from ledger.config import Settings
from ledger.ratelimit import make_redis

DB = "postgresql+psycopg://u:p@localhost:5432/db"
TOKEN = "x" * 32


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("ENVIRONMENT", "METRICS_TOKEN", "REDIS_URL"):
        monkeypatch.delenv(var, raising=False)


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, database_url=DB, **values)


def test_development_is_the_default_and_needs_no_token() -> None:
    s = settings()
    assert s.environment == "development"
    assert s.metrics_token is None


@pytest.mark.parametrize("token", [None, ""])
def test_production_without_a_metrics_token_refuses_to_start(token: str | None) -> None:
    with pytest.raises(ValidationError, match="requires METRICS_TOKEN"):
        settings(environment="production", metrics_token=token)


def test_production_with_a_metrics_token_starts() -> None:
    s = settings(environment="production", metrics_token=TOKEN)
    assert s.metrics_token is not None
    assert s.metrics_token.get_secret_value() == TOKEN


def test_environment_is_read_from_the_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(ValidationError, match="requires METRICS_TOKEN"):
        settings()
    monkeypatch.setenv("METRICS_TOKEN", TOKEN)
    assert settings().environment == "production"


def test_a_startup_error_does_not_print_the_database_password() -> None:
    """Pydantic puts the input in its errors by default; here the input holds
    DATABASE_URL (and REDIS_URL), and a start-up error lands in the deploy log.
    Short URL on purpose: pydantic cuts long inputs in the middle, which hides
    a password by luck; this one would be printed whole without the setting."""
    secret = "hunter2"  # noqa: S105 - a fake, planted to prove it never leaks
    with pytest.raises(ValidationError) as caught:
        Settings(
            _env_file=None, environment="production", database_url=f"postgresql://u:{secret}@d/x"
        )
    assert "requires METRICS_TOKEN" in str(caught.value)
    assert secret not in str(caught.value)
    assert secret not in repr(caught.value)


@pytest.mark.parametrize("value", ["prod", "Production", "staging", ""])
def test_unknown_environments_are_rejected(value: str) -> None:
    with pytest.raises(ValidationError):
        settings(environment=value)


@pytest.mark.parametrize(
    ("url", "tls"),
    [("redis://localhost:6379/0", False), ("rediss://default:pw@example.com:6380/0", True)],
)
def test_rediss_urls_get_a_tls_connection(url: str, tls: bool) -> None:
    """No connection is opened: redis-py connects lazily, on the first command."""
    client = make_redis(settings(redis_url=url))
    connection_class = client.connection_pool.connection_class
    assert issubclass(connection_class, redis.SSLConnection) is tls
