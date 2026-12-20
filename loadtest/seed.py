"""Seed merchants and customer accounts for the k6 load tests.

    uv run python -m loadtest.seed --merchants 100 --customers 5

Writes straight to the database through the same services the app uses
(no HTTP), so seeding is fast and doesn't spend the rate limit we are about
to measure. Each run creates *new* merchants: nothing can be deleted
(the ledger is append-only), and runs never share state.

The keys are written to loadtest/keys.json (gitignored, mode 0600) for the
k6 scripts. They are real keys for whatever database DATABASE_URL points at,
so never seed a shared database with this. It lives outside src/ on purpose:
the production image does not ship a tool that mints keys in bulk.

Exit codes: 0 ok, 2 bad arguments (argparse).
"""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from ledger.config import Settings, get_settings
from ledger.db.session import make_engine, make_session_factory
from ledger.models import OwnerType
from ledger.services import api_keys
from ledger.services.accounts import create_account

DEFAULT_OUT = Path(__file__).with_name("keys.json")


@dataclass(frozen=True, slots=True)
class SeededMerchant:
    merchant_id: str
    api_key: str
    customer_ids: list[str]


def seed(session: Session, merchants: int, customers: int) -> list[SeededMerchant]:
    """Create the accounts and keys in the caller's transaction."""
    seeded = []
    for _ in range(merchants):
        issued = api_keys.create_merchant_with_key(session)
        customer_ids = [
            str(create_account(session, OwnerType.CUSTOMER, "INR").id) for _ in range(customers)
        ]
        seeded.append(SeededMerchant(str(issued.merchant_id), issued.plaintext, customer_ids))
    return seeded


def write_keys(path: Path, seeded: Sequence[SeededMerchant]) -> None:
    """Write the file readable by its owner only, replacing it atomically."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump([asdict(s) for s in seeded], f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)  # the mode in os.open only applies if tmp was new
    os.replace(tmp, path)


def _positive(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 10_000:
        raise argparse.ArgumentTypeError("must be between 1 and 10000")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m loadtest.seed", description="Seed merchants + customers for k6."
    )
    parser.add_argument("--merchants", type=_positive, default=100)
    parser.add_argument("--customers", type=_positive, default=5, help="per merchant")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    return parser


def main(argv: Sequence[str] | None = None, settings: Settings | None = None) -> int:
    args = _parser().parse_args(argv)
    engine = make_engine((settings or get_settings()).database_url, pool_size=1, max_overflow=0)
    try:
        with make_session_factory(engine)() as session, session.begin():
            seeded = seed(session, args.merchants, args.customers)
    finally:
        engine.dispose()
    # Written only after COMMIT: the file never holds keys that weren't saved.
    write_keys(args.out, seeded)
    print(
        f"seeded {len(seeded)} merchants x {args.customers} customers; keys in {args.out}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
