"""python -m ledger.cli, end to end against real Postgres."""

import os
import subprocess
import sys
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from ledger import cli
from ledger.config import Settings
from ledger.services.api_keys import find_active_merchant
from tests.integration.conftest import REPO_ROOT, create_account


def run(
    database_url: str, capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, dict[str, str], str]:
    """Run the CLI in-process; return (exit code, parsed stdout fields, stderr)."""
    code = cli.main(list(argv), settings=Settings(database_url=database_url))
    out, err = capsys.readouterr()
    fields = dict(
        (name.strip(), value.strip())
        for name, value in (line.split(":", 1) for line in out.splitlines() if ": " in line)
    )
    return code, fields, err


def active_merchant(engine: Engine, plaintext: str) -> uuid.UUID | None:
    with Session(engine) as s, s.begin():
        return find_active_merchant(s, plaintext)


def test_create_merchant_prints_a_working_key_once(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(database_url, capsys, "create-merchant")
    assert code == 0
    assert set(out) == {"merchant_id", "key_id", "api_key"}
    assert active_merchant(engine, out["api_key"]) == uuid.UUID(out["merchant_id"])
    assert cli.SHOW_ONCE in err


def test_create_key_for_an_existing_merchant(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _, first, _ = run(database_url, capsys, "create-merchant")
    code, second, _ = run(database_url, capsys, "create-key", "--merchant-id", first["merchant_id"])
    assert code == 0
    assert second["merchant_id"] == first["merchant_id"]
    assert second["api_key"] != first["api_key"]
    assert active_merchant(engine, second["api_key"]) == uuid.UUID(first["merchant_id"])


def test_create_key_for_a_customer_is_refused_and_prints_no_key(
    database_url: str, client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    customer = create_account(client, "customer")
    code, out, err = run(database_url, capsys, "create-key", "--merchant-id", str(customer))
    assert code == 1
    assert out == {}
    assert "invalid_account" in err


def test_revoke_key_then_the_key_stops_working(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _, key, _ = run(database_url, capsys, "create-merchant")
    code, _, _ = run(database_url, capsys, "revoke-key", "--key-id", key["key_id"])
    assert code == 0
    assert active_merchant(engine, key["api_key"]) is None

    code, _, err = run(database_url, capsys, "revoke-key", "--key-id", key["key_id"])
    assert code == 1
    assert "key_already_revoked" in err


def test_bad_arguments_exit_2(database_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        run(database_url, capsys, "revoke-key", "--key-id", "not-a-uuid")
    assert exc_info.value.code == 2


def test_runs_as_a_module(database_url: str, engine: Engine) -> None:
    """The real entry point: a subprocess reading DATABASE_URL from the environment."""
    result = subprocess.run(
        [sys.executable, "-m", "ledger.cli", "create-merchant"],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    key = next(line.split()[-1] for line in lines if line.startswith("api_key"))
    assert active_merchant(engine, key) is not None
