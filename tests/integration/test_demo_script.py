"""scripts/demo.sh, run for real against a real server and Postgres.

The script is what a reviewer runs against the live demo, so it is tested
the way they use it: a subprocess with BASE_URL and DEMO_KEY, checked by its
exit status (0 only if every step and "break it" check gave the expected
answer) and its output.

Both JSON paths are covered: jq (if installed; GitHub's Ubuntu runners have
it) and the sed/awk fallback (DEMO_JQ=0), since a reviewer may have either.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import Engine

from tests.integration.conftest import create_merchant
from tests.integration.live_server import serve

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "demo.sh"
BASH = shutil.which("bash") or "/bin/bash"  # an absolute path, not a PATH lookup at run time


def bash(env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 (fixed argv: our own script, no user input)
        [BASH, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=timeout, check=False
    )


def run_demo(base_url: str, api_key: str, *, jq: bool, timeout: float = 120) -> str:
    env = {**os.environ, "BASE_URL": base_url, "DEMO_KEY": api_key, "DEMO_JQ": "1" if jq else "0"}
    done = bash(env, timeout)
    assert done.returncode == 0, f"stdout:\n{done.stdout}\nstderr:\n{done.stderr}"
    assert api_key not in done.stdout + done.stderr  # never printed
    assert "\033[" not in done.stdout  # no colour codes when not on a terminal
    # One space between words, so the checks don't depend on column widths.
    return "\n".join(" ".join(line.split()) for line in done.stdout.splitlines())


@pytest.mark.parametrize(
    "jq",
    [
        pytest.param(
            True,
            id="jq",
            marks=pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed"),
        ),
        pytest.param(False, id="sed-awk"),
    ],
)
def test_the_demo_runs_end_to_end(database_url: str, engine: Engine, jq: bool) -> None:
    merchant = create_merchant(engine)
    with serve(database_url, pool_size=2) as url:
        out = run_demo(url, merchant.api_key, jq=jq)

    assert f"JSON parsing with: {'jq' if jq else 'sed/awk'}" in out
    # The ledger, as printed: both legs of the capture and of the refund.
    assert "customer capture -Rs 500.00" in out
    assert "merchant capture +Rs 500.00" in out
    assert "merchant refund -Rs 200.00" in out
    assert "customer refund +Rs 200.00" in out
    assert out.count("TOTAL (always 0) Rs 0.00") == 2  # before and after "break it"
    assert "customer's balance: -Rs 300.00" in out
    assert "replayed byte for byte" in out
    assert "refused (422 refund_exceeds_available): only Rs 300.00 is left" in out
    assert "refused (409 invalid_transition)" in out
    assert out.rstrip().endswith("All checks passed.")


def test_the_demo_waits_out_the_rate_limit_and_still_charges_once(
    database_url: str, redis_url: str, engine: Engine
) -> None:
    """Burst 3, 1 token/s: the script's 9 limited requests must hit 429s,
    wait (Retry-After) and retry with the same key, and still pass every
    check (one payment, 4 entries)."""
    merchant = create_merchant(engine)
    with serve(database_url, pool_size=2, rate_limit=(redis_url, 3, 1)) as url:
        out = run_demo(url, merchant.api_key, jq=False)
    assert "busy: the demo's shared rate limit is used up; retrying in" in out
    assert out.rstrip().endswith("All checks passed.")


def test_the_demo_fails_loudly_with_a_wrong_key(database_url: str) -> None:
    with serve(database_url, pool_size=2) as url:
        env = {**os.environ, "BASE_URL": url, "DEMO_KEY": "sk_not_a_real_key", "DEMO_JQ": "0"}
        done = bash(env, 60)
    assert done.returncode == 1
    assert "FAILED: expected HTTP 201, got 401" in done.stderr


def test_the_demo_needs_both_settings() -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("BASE_URL", "DEMO_KEY")}
    done = bash(env, 30)
    assert done.returncode != 0
    assert "set BASE_URL" in done.stderr
