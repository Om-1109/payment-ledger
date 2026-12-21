"""render.yaml must ask for every secret-like setting in the dashboard.

A setting the blueprint doesn't list is silently unset on Render: for
DEMO_API_KEY that means a live playground saying "demo not configured".
``sync: false`` = Render prompts for the value and this file never holds it.

Parsed with a regex, not a YAML library: PyYAML is only an indirect
dependency (via uvicorn[standard]), and this checks one simple shape.
"""

import re
from pathlib import Path

import pytest
from pydantic import SecretStr

from ledger.config import Settings

RENDER_YAML = Path(__file__).resolve().parents[2] / "render.yaml"


def env_var_blocks() -> dict[str, str]:
    """``- key: NAME`` -> the lines up to the next ``- key:`` (or the next service)."""
    text = RENDER_YAML.read_text()
    blocks: dict[str, str] = {}
    for match in re.finditer(r"^\s*- key: (\w+)\n((?:(?!\s*- ).*\n)*)", text, re.MULTILINE):
        blocks[match.group(1)] = match.group(2)
    return blocks


def secret_settings() -> list[str]:
    """Every SecretStr setting, as its environment variable name."""
    return sorted(
        name.upper()
        for name, field in Settings.model_fields.items()
        if field.annotation is not None and SecretStr in getattr(field.annotation, "__args__", ())
    )


def test_the_secret_settings_are_the_ones_we_expect() -> None:
    """If this changes, a new secret was added: check it is in render.yaml."""
    assert secret_settings() == ["DEMO_API_KEY", "METRICS_TOKEN"]


@pytest.mark.parametrize("key", [*secret_settings(), "DATABASE_URL"])
def test_each_secret_is_prompted_for_in_the_dashboard(key: str) -> None:
    blocks = env_var_blocks()
    assert key in blocks, f"render.yaml doesn't list {key}"
    lines = [line.split("#")[0].strip() for line in blocks[key].splitlines()]
    assert "sync: false" in lines, f"{key} must be `sync: false`"
    assert not any(line.startswith("value:") for line in lines), f"{key} has a value in the file"
