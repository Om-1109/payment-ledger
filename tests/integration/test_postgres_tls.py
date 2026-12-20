"""DATABASE_URL query parameters reach psycopg: ``?sslmode=require`` really
means TLS, for migrations and for the app's engine.

Managed Postgres services require TLS (e.g. Neon, the runner-up in ADR 0007),
and the only thing standing between the URL and the connection is SQLAlchemy
passing ``sslmode`` through. Its own container: ``postgres:16`` (Debian) ships
a self-signed "snakeoil" certificate its ``postgres`` user can read, so TLS is
two server flags away. Most tests use ``require`` (encrypted, certificate
not checked); the last one shows ``verify-full``, what the deploy uses for
Neon, really checks the certificate: it refuses this self-signed one.
"""

from collections.abc import Iterator

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, exc, text
from testcontainers.community.postgres import PostgresContainer

from ledger.db.session import make_engine
from tests.integration.conftest import REPO_ROOT

SSL_FLAGS = (
    "-c ssl=on"
    " -c ssl_cert_file=/etc/ssl/certs/ssl-cert-snakeoil.pem"
    " -c ssl_key_file=/etc/ssl/private/ssl-cert-snakeoil.key"
)
USES_TLS = text("select ssl from pg_stat_ssl where pid = pg_backend_pid()")


@pytest.fixture(scope="module")
def tls_url() -> Iterator[str]:
    """URL of a TLS-enabled Postgres 16, migrated, with ``?sslmode=require``."""
    with PostgresContainer("postgres:16", driver="psycopg").with_command(SSL_FLAGS) as pg:
        url = f"{pg.get_connection_url()}?sslmode=require"
        cfg = Config(str(REPO_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")  # migrations over TLS, as the pre-deploy step runs them
        yield url


@pytest.fixture
def tls_engine(tls_url: str) -> Iterator[Engine]:
    engine = make_engine(tls_url, pool_size=1, max_overflow=0)
    yield engine
    engine.dispose()


def test_sslmode_require_gives_an_encrypted_connection(tls_engine: Engine) -> None:
    with tls_engine.connect() as conn:
        assert conn.scalar(USES_TLS) is True


def test_the_schema_was_migrated_over_tls(tls_engine: Engine) -> None:
    with tls_engine.connect() as conn:
        version = conn.scalar(text("select version_num from alembic_version"))
    assert version is not None


def test_without_sslmode_the_same_server_is_not_forced_to_tls(tls_url: str) -> None:
    """Control: libpq's default (prefer) may or may not use TLS; disable never does.
    Shows the assertion above measures the URL's sslmode, not the server."""
    engine = make_engine(tls_url.replace("sslmode=require", "sslmode=disable"), 1, 0)
    try:
        with engine.connect() as conn:
            assert conn.scalar(USES_TLS) is False
    finally:
        engine.dispose()


def test_sslmode_require_is_refused_by_a_server_without_tls(database_url: str) -> None:
    """The session's normal test DB (postgres:16-alpine) has TLS off: with
    ``require`` the connection must fail, not silently fall back to plain text."""
    engine = make_engine(f"{database_url}?sslmode=require", 1, 0)
    try:
        with pytest.raises(exc.OperationalError) as caught:
            engine.connect().close()
        assert isinstance(caught.value.orig, psycopg.OperationalError)
        assert "SSL" in str(caught.value.orig)
    finally:
        engine.dispose()


def test_verify_full_refuses_a_certificate_no_trusted_ca_signed(tls_url: str) -> None:
    """What the deploy uses for Neon (ADR 0007): ``verify-full`` checks the
    server certificate against the system CA store (``sslrootcert=system``,
    libpq >= 16) and the host name. Our test server's certificate is
    self-signed, so the connection must be refused: proof that verification
    happens, rather than encryption alone (which ``require`` gives)."""
    url = tls_url.replace("sslmode=require", "sslmode=verify-full&sslrootcert=system")
    engine = make_engine(url, 1, 0)
    try:
        with pytest.raises(exc.OperationalError) as caught:
            engine.connect().close()
        assert "certificate verify failed" in str(caught.value.orig)
    finally:
        engine.dispose()
