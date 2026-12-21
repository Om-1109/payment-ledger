"""One version: pyproject.toml. The app reports it (OpenAPI, /docs) from the
installed package's metadata, so a release can't show a stale number."""

import tomllib
from importlib.metadata import version
from pathlib import Path

from ledger.config import Settings
from ledger.main import create_app

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def project_version() -> str:
    version_: str = tomllib.loads(PYPROJECT.read_text())["project"]["version"]
    return version_


def test_the_installed_package_has_the_pyproject_version() -> None:
    """Fails if the environment is stale (run `uv sync`) or uv.lock wasn't updated."""
    assert version("payment-ledger") == project_version()


def test_the_api_reports_the_pyproject_version() -> None:
    # Building the app connects to nothing: the engine and Redis client are lazy.
    app = create_app(
        Settings(database_url="postgresql+psycopg://u:p@unused/db", rate_limit_enabled=False)
    )
    assert app.version == project_version()
    assert app.openapi()["info"]["version"] == project_version()
