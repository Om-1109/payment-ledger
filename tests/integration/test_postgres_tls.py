"""DATABASE_URL query parameters reach psycopg: ``?sslmode=require`` really
means TLS, for migrations and for the app's engine.

Managed Postgres services require TLS (Neon, ADR 0007), and the only thing
standing between the URL and the connection is SQLAlchemy passing ``sslmode``
through. Its own container: at start-up it makes a throwaway CA and a server
certificate signed by it (``postgres:16`` has openssl), so ``verify-full`` can
be tested both ways: it connects when ``sslrootcert`` names the signing CA, and
refuses a CA bundle that doesn't hold it, or a host name the certificate
doesn't list.

``sslrootcert`` is always a file path, never ``system``: psycopg-binary
bundles its own OpenSSL, whose default CA location (``/usr/lib/psycopg-openssl``)
doesn't exist on Debian, so ``system`` trusts nothing and every certificate,
Neon's included, fails with "certificate verify failed" (the first deploy).
"""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, exc, make_url, text
from testcontainers.community.postgres import PostgresContainer

from ledger.db.session import make_engine
from tests.integration.conftest import REPO_ROOT

# Runs as root before Postgres starts: a CA, a server certificate it signs for
# "localhost" only (no IP addresses, so connecting by IP must fail the host name
# check), then the image's own entrypoint, which initialises the DB as usual.
MAKE_CERTS_AND_START = r"""
set -eu
mkdir -p /certs && cd /certs
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 \
  -subj "/CN=ledger test CA" -keyout ca.key -out ca.crt
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=localhost \
  -keyout server.key -out server.csr
printf 'subjectAltName=DNS:localhost\n' > san.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 \
  -extfile san.ext -out server.crt
chown postgres server.key server.crt && chmod 600 server.key
exec docker-entrypoint.sh postgres -c ssl=on \
  -c ssl_cert_file=/certs/server.crt -c ssl_key_file=/certs/server.key
"""
# The CA bundle the deploy trusts (Debian's ca-certificates, in our image and
# on Ubuntu runners): public CAs only, so not our throwaway one.
DEBIAN_CA_BUNDLE = Path("/etc/ssl/certs/ca-certificates.crt")
USES_TLS = text("select ssl from pg_stat_ssl where pid = pg_backend_pid()")


@dataclass(frozen=True)
class TlsServer:
    url: str  # migrated, with ?sslmode=require
    ca_file: Path  # the CA that signed the server's certificate


@pytest.fixture(scope="module")
def tls_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TlsServer]:
    """A TLS-enabled Postgres 16 with a CA-signed certificate, migrated."""
    container = (
        PostgresContainer("postgres:16", driver="psycopg")
        .with_kwargs(entrypoint=["sh", "-c"])
        .with_command([MAKE_CERTS_AND_START])
    )
    with container as pg:
        ca = pg.exec(["cat", "/certs/ca.crt"])
        assert ca.exit_code == 0, ca.output
        ca_file = tmp_path_factory.mktemp("tls") / "ca.crt"
        ca_file.write_bytes(ca.output)
        url = f"{pg.get_connection_url()}?sslmode=require"
        cfg = Config(str(REPO_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")  # migrations over TLS, as the deploy runs them
        yield TlsServer(url, ca_file)


@pytest.fixture(scope="module")
def tls_url(tls_server: TlsServer) -> str:
    return tls_server.url


def verify_full(server: TlsServer, ca_file: Path, host: str | None = None) -> str:
    """The server's URL in the deploy's form: verify-full with an explicit CA file."""
    url = make_url(server.url)
    url = url.set(
        host=host or url.host, query={"sslmode": "verify-full", "sslrootcert": str(ca_file)}
    )
    return url.render_as_string(hide_password=False)


def connect_error(url: str) -> str:
    """Connect with ``url``; return the driver's error message (the test fails if it connects)."""
    engine = make_engine(url, 1, 0)
    try:
        with pytest.raises(exc.OperationalError) as caught:
            engine.connect().close()
        return str(caught.value.orig)
    finally:
        engine.dispose()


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


def test_verify_full_connects_when_sslrootcert_names_the_signing_ca(
    tls_server: TlsServer,
) -> None:
    """The deploy's form (``sslmode=verify-full&sslrootcert=<file>``) connects,
    encrypted, when the file holds the CA that signed the server's certificate."""
    engine = make_engine(verify_full(tls_server, tls_server.ca_file), 1, 0)
    try:
        with engine.connect() as conn:
            assert conn.scalar(USES_TLS) is True
    finally:
        engine.dispose()


@pytest.mark.skipif(not DEBIAN_CA_BUNDLE.is_file(), reason="no Debian/Ubuntu CA bundle here")
def test_verify_full_refuses_a_certificate_the_bundle_does_not_trust(
    tls_server: TlsServer,
) -> None:
    """Verification really happens: the public CA bundle (the deploy's
    ``sslrootcert``) doesn't hold our throwaway CA, so the connection is refused.
    ``require`` would have connected (encryption without verification)."""
    error = connect_error(verify_full(tls_server, DEBIAN_CA_BUNDLE))
    assert "certificate verify failed" in error


def test_verify_full_checks_the_host_name(tls_server: TlsServer) -> None:
    """Right CA, wrong name: the certificate lists only "localhost", so the same
    server reached as 127.0.0.1 is refused (what stops a CA-signed impostor)."""
    host = make_url(tls_server.url).host
    assert host == "localhost", f"the certificate only names localhost, not {host}"
    error = connect_error(verify_full(tls_server, tls_server.ca_file, host="127.0.0.1"))
    assert "does not match host name" in error
