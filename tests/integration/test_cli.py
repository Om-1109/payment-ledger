"""python -m ledger.cli, end to end against real Postgres."""

import os
import subprocess
import sys
import uuid

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from ledger import cli
from ledger.config import Settings
from ledger.ratelimit import BucketLimit
from ledger.services.api_keys import authenticate
from tests.integration.conftest import REPO_ROOT, insert_account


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
        found = authenticate(s, plaintext)
    return None if found is None else found.merchant_id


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
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    customer = insert_account(engine, "customer")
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


# ------------------------------------------------------------------ rate limits (0006)


def limit_seen_by_auth(engine: Engine, plaintext: str) -> BucketLimit | None:
    """What the next request's auth lookup will hand the rate limiter."""
    with Session(engine) as s, s.begin():
        found = authenticate(s, plaintext)
    assert found is not None
    return found.rate_limit


def test_set_rate_limit_applies_to_the_merchants_next_lookup(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _, merchant, _ = run(database_url, capsys, "create-merchant")
    code, out, err = run(
        database_url, capsys, "set-rate-limit",
        "--merchant-id", merchant["merchant_id"], "--burst", "10", "--refill-per-min", "6",
    )  # fmt: skip
    assert code == 0, err
    assert (out["merchant_id"], out["burst"], out["refill_per_min"]) == (
        merchant["merchant_id"], "10", "6",
    )  # fmt: skip
    assert "api_key" not in out and cli.SHOW_ONCE not in err  # no secret involved
    assert limit_seen_by_auth(engine, merchant["api_key"]) == BucketLimit(10, 6)


def test_set_rate_limit_again_replaces_it_even_with_a_looser_one(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _, merchant, _ = run(database_url, capsys, "create-merchant")
    mid = merchant["merchant_id"]
    run(
        database_url,
        capsys,
        "set-rate-limit",
        "--merchant-id",
        mid,
        "--burst",
        "10",
        "--refill-per-min",
        "6",
    )
    code, _, err = run(
        database_url,
        capsys,
        "set-rate-limit",
        "--merchant-id",
        mid,
        "--burst",
        "500",
        "--refill-per-min",
        "60000",
    )
    assert code == 0, err
    assert limit_seen_by_auth(engine, merchant["api_key"]) == BucketLimit(500, 60_000)


@pytest.mark.parametrize("command", ["set-rate-limit", "clear-rate-limit"])
@pytest.mark.parametrize("target", ["customer", "unknown"])
def test_rate_limit_commands_refuse_anything_but_a_merchant(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str], command: str, target: str
) -> None:
    account = insert_account(engine, "customer") if target == "customer" else uuid.uuid4()
    limit = ["--burst", "10", "--refill-per-min", "6"] if command == "set-rate-limit" else []
    code, out, err = run(database_url, capsys, command, "--merchant-id", str(account), *limit)
    assert code == 1
    assert out == {}
    assert "invalid_account" in err


@pytest.mark.parametrize(
    ("burst", "refill"),
    [("0", "6"), ("10", "0"), ("100001", "6"), ("10", "6000001"), ("1.5", "6"), ("ten", "6")],
    ids=["no-burst", "no-refill", "burst-too-big", "refill-too-fast", "not-int", "not-number"],
)
def test_set_rate_limit_out_of_range_is_a_usage_error(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str], burst: str, refill: str
) -> None:
    merchant = insert_account(engine, "merchant")
    with pytest.raises(SystemExit) as exc_info:
        run(
            database_url, capsys, "set-rate-limit",
            "--merchant-id", str(merchant), "--burst", burst, "--refill-per-min", refill,
        )  # fmt: skip
    assert exc_info.value.code == 2


def test_clear_rate_limit_restores_the_default_and_is_safe_to_repeat(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _, merchant, _ = run(database_url, capsys, "create-merchant")
    mid = merchant["merchant_id"]
    run(
        database_url,
        capsys,
        "set-rate-limit",
        "--merchant-id",
        mid,
        "--burst",
        "10",
        "--refill-per-min",
        "6",
    )

    code = cli.main(
        ["clear-rate-limit", "--merchant-id", mid], settings=Settings(database_url=database_url)
    )
    out, _ = capsys.readouterr()
    assert code == 0
    assert "back on the global default" in out
    assert limit_seen_by_auth(engine, merchant["api_key"]) is None

    code = cli.main(
        ["clear-rate-limit", "--merchant-id", mid], settings=Settings(database_url=database_url)
    )
    out, _ = capsys.readouterr()
    assert code == 0
    assert "had no override" in out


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
