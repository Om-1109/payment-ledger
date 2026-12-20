"""``python -m ledger.cli check-invariants`` and ``ledger.invariants.check_all``.

Scoped to one fresh merchant per test (``--merchant-id``): the session's
database is shared, and other tests insert deliberately broken payments
(status without postings, no audit rows), so a whole-database check here
would depend on which tests ran first. The global "ledger sums to 0" check
always covers the whole ledger; the deferred trigger keeps it true.
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from ledger import cli
from ledger.config import Settings
from ledger.invariants import check_all
from ledger.services.state_machine import PaymentStatus
from tests.integration.conftest import (
    Merchant,
    create_customer,
    create_merchant,
    insert_account,
    insert_payment,
)
from tests.integration.payments_client import PaymentsClient


def run(database_url: str, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = cli.main(["check-invariants", *argv], settings=Settings(database_url=database_url))
    return code, capsys.readouterr().out


def valid_payments(client: TestClient, merchant: Merchant) -> list[uuid.UUID]:
    """Three payments made through the API: authorized, captured, partly refunded."""
    pay = PaymentsClient(client, merchant)
    customer = create_customer(client, merchant)
    ids = []
    for steps in range(3):
        resp = pay.authorize(customer, 10_000)
        assert resp.status_code == 201, resp.text
        pid = uuid.UUID(resp.json()["id"])
        if steps >= 1:
            assert pay.capture(pid).status_code == 200
        if steps >= 2:
            assert pay.refund(pid, 4_000).status_code == 200
        ids.append(pid)
    return ids


def broken_payment(engine: Engine, merchant: Merchant) -> uuid.UUID:
    """Captured, but no capture entries and no audit rows: inserted behind the API."""
    return insert_payment(
        engine, merchant.id, insert_account(engine), status=PaymentStatus.CAPTURED
    )


def test_payments_made_through_the_api_pass(
    database_url: str, engine: Engine, client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    merchant = create_merchant(engine)
    valid_payments(client, merchant)
    code, out = run(database_url, capsys, "--merchant-id", str(merchant.id))
    assert code == 0, out
    assert f"checked 3 payments (merchant {merchant.id})" in out
    assert "ok: no invariant violations" in out


def test_a_broken_payment_fails_and_is_named(
    database_url: str, engine: Engine, client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    merchant = create_merchant(engine)
    valid_payments(client, merchant)
    bad = broken_payment(engine, merchant)
    code, out = run(database_url, capsys, "--merchant-id", str(merchant.id))
    assert code == 1
    assert "checked 4 payments" in out
    assert f"payment {bad}: status captured but capture entries are []" in out
    assert f"payment {bad}: audit: no audit rows" in out
    assert "FAIL: 2 invariant violation(s)" in out


def test_other_merchants_are_out_of_scope(
    database_url: str, engine: Engine, client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    clean, dirty = create_merchant(engine), create_merchant(engine)
    valid_payments(client, clean)
    broken_payment(engine, dirty)
    code, out = run(database_url, capsys, "--merchant-id", str(clean.id))
    assert code == 0, out


@pytest.mark.parametrize("batch_size", [1, 2, 3, 1000])
def test_batching_checks_every_payment_exactly_once(
    engine: Engine, client: TestClient, batch_size: int
) -> None:
    merchant = create_merchant(engine)
    valid_payments(client, merchant)
    bad = broken_payment(engine, merchant)
    report = check_all(engine, merchant_id=merchant.id, batch_size=batch_size)
    assert report.payments_checked == 4
    assert report.problem_count == 2
    assert all(str(bad) in p for p in report.problems)


def test_only_the_first_problems_are_kept_but_all_are_counted(engine: Engine) -> None:
    merchant = create_merchant(engine)
    for _ in range(3):
        broken_payment(engine, merchant)  # 2 problems each
    report = check_all(engine, merchant_id=merchant.id, batch_size=2, keep=5)
    assert report.problem_count == 6
    assert len(report.problems) == 5
    assert not report.ok


def test_the_cli_says_when_problems_were_cut(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    merchant = create_merchant(engine)
    for _ in range(13):
        broken_payment(engine, merchant)  # 26 problems > the 25 printed
    code, out = run(database_url, capsys, "--merchant-id", str(merchant.id))
    assert code == 1
    assert "FAIL: 26 invariant violation(s) (first 25 shown)" in out
    assert sum(line.startswith("  payment ") for line in out.splitlines()) == 25


def test_a_merchant_with_no_payments_passes(
    database_url: str, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = run(database_url, capsys, "--merchant-id", str(uuid.uuid4()))
    assert code == 0
    assert "checked 0 payments" in out


@pytest.mark.parametrize("bad", ["0", "-1", "x"])
def test_batch_size_must_be_a_positive_int(
    database_url: str, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    with pytest.raises(SystemExit) as exc:
        run(database_url, capsys, "--batch-size", bad)
    assert exc.value.code == 2
