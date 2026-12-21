"""The DATABASE_URL forms we document must work with psycopg-binary.

``sslrootcert=system`` doesn't: psycopg-binary bundles its own OpenSSL, whose
default CA location doesn't exist on Debian, so every certificate fails to
verify (the first Render deploy). The TLS integration test proves the
explicit-file form works; this keeps the copy-paste examples in step with it.
"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCUMENTED = [".env.example", "render.yaml", "docs/runbook.md"]
CA_BUNDLE = "sslrootcert=/etc/ssl/certs/ca-certificates.crt"


@pytest.mark.parametrize("name", DOCUMENTED)
def test_url_examples_never_use_sslrootcert_system(name: str) -> None:
    # Only lines with a URL in them: the prose around them warns against it by name.
    urls = [line for line in (ROOT / name).read_text().splitlines() if "sslmode=" in line]
    assert urls, f"no DATABASE_URL example in {name}"
    assert not [line for line in urls if "sslrootcert=system" in line]


@pytest.mark.parametrize("name", DOCUMENTED)
def test_examples_use_verify_full_with_the_ca_bundle(name: str) -> None:
    assert f"sslmode=verify-full&{CA_BUNDLE}" in (ROOT / name).read_text()
