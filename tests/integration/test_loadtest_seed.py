"""loadtest/seed.py against real Postgres: the keys file k6 reads."""

import json
import stat
import uuid
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from ledger.config import Settings
from ledger.models import Account, OwnerType
from ledger.services.api_keys import authenticate
from loadtest import seed


def run_seed(database_url: str, out: Path, *argv: str) -> list[dict[str, object]]:
    code = seed.main([*argv, "--out", str(out)], settings=Settings(database_url=database_url))
    assert code == 0
    data: list[dict[str, object]] = json.loads(out.read_text())
    return data


def test_seed_writes_working_keys_and_customers(
    database_url: str, engine: Engine, tmp_path: Path
) -> None:
    out = tmp_path / "keys.json"
    data = run_seed(database_url, out, "--merchants", "3", "--customers", "2")

    assert len(data) == 3
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with Session(engine) as s, s.begin():
        for entry in data:
            assert set(entry) == {"merchant_id", "api_key", "customer_ids"}
            found = authenticate(s, str(entry["api_key"]))
            assert found is not None
            assert found.merchant_id == uuid.UUID(str(entry["merchant_id"]))
            ids = entry["customer_ids"]
            assert isinstance(ids, list)
            assert len(ids) == 2
            owners = s.scalars(
                select(Account.owner_type).where(Account.id.in_(uuid.UUID(i) for i in ids))
            ).all()
            assert owners == [OwnerType.CUSTOMER] * 2


def test_seed_replaces_an_existing_file_and_tightens_its_mode(
    database_url: str, tmp_path: Path
) -> None:
    out = tmp_path / "keys.json"
    out.write_text("old")
    out.chmod(0o644)
    first = run_seed(database_url, out, "--merchants", "1", "--customers", "1")
    second = run_seed(database_url, out, "--merchants", "1", "--customers", "1")

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert first[0]["merchant_id"] != second[0]["merchant_id"]  # every run is fresh
    assert not out.with_name("keys.json.tmp").exists()
