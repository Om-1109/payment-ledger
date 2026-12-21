"""The image's start scripts (bin/) and how render.yaml and the Dockerfile use them.

Render's first deploy failed with exit 127: it passed the inline
`/bin/sh -c "alembic ... && exec uvicorn ..."` to sh as one quoted word.
These tests pin the fix without Docker: the scripts run under /bin/sh with
fake `alembic` and `uvicorn` on PATH that log their arguments, and the deploy
config must name the script as one bare absolute path.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "bin"
SH = "/bin/sh"  # the slim image's sh is dash; tests use the host's POSIX sh


def fake_tools(tmp_path: Path, *, alembic_exit: int = 0) -> Path:
    """Fake `alembic` and `uvicorn` that append "name args" to calls.log."""
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    for name, code in (("alembic", alembic_exit), ("uvicorn", 0)):
        tool = fakes / name
        tool.write_text(f'#!/bin/sh\necho "{name} $*" >> "{tmp_path}/calls.log"\nexit {code}\n')
        tool.chmod(0o755)
    return fakes


def run(script: str, fakes: Path, port: str | None) -> subprocess.CompletedProcess[str]:
    env = {"PATH": f"{fakes}{os.pathsep}/usr/bin:/bin"}
    if port is not None:
        env["PORT"] = port
    return subprocess.run(  # noqa: S603 (fixed argv: our own script, no user input)
        [SH, str(BIN / script)], env=env, capture_output=True, text=True, check=False
    )


def calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


UVICORN = "uvicorn ledger.main:create_app --factory --host 0.0.0.0 --port"


@pytest.mark.parametrize(("port", "expected"), [("10000", "10000"), (None, "8000")])
def test_serve_listens_on_port_or_8000(tmp_path: Path, port: str | None, expected: str) -> None:
    result = run("serve", fake_tools(tmp_path), port)
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == [f"{UVICORN} {expected}"]


def test_migrate_and_serve_migrates_first(tmp_path: Path) -> None:
    result = run("migrate-and-serve", fake_tools(tmp_path), "10000")
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == ["alembic upgrade head", f"{UVICORN} 10000"]


def test_failed_migration_never_starts_the_server(tmp_path: Path) -> None:
    result = run("migrate-and-serve", fake_tools(tmp_path, alembic_exit=3), "10000")
    assert result.returncode == 3
    assert calls(tmp_path) == ["alembic upgrade head"]


@pytest.mark.parametrize("script", ["serve", "migrate-and-serve"])
def test_scripts_are_executable_posix_sh(script: str) -> None:
    path = BIN / script
    assert path.read_text().startswith("#!/bin/sh\n")
    assert os.access(path, os.X_OK)  # also forced by COPY --chmod in the Dockerfile


def test_render_docker_command_is_one_bare_path() -> None:
    """Any way of splitting the field gives the same argv: a single path."""
    match = re.search(r"^\s*dockerCommand:\s*(.+?)\s*$", (ROOT / "render.yaml").read_text(), re.M)
    assert match is not None
    command = match.group(1)
    assert re.fullmatch(r"/app/bin/[a-z-]+", command), command
    assert (BIN / Path(command).name).is_file()


def test_dockerfile_ships_bin_and_runs_serve() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY --chmod=0755 bin ./bin" in dockerfile
    assert 'CMD ["/app/bin/serve"]' in dockerfile
