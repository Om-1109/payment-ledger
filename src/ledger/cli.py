"""Admin CLI for merchants and their API keys (ADR 0004).

    python -m ledger.cli create-merchant
    python -m ledger.cli create-key --merchant-id <uuid>
    python -m ledger.cli revoke-key --key-id <uuid>

Reads DATABASE_URL from the environment / .env, like the app. Each command is
one transaction. A new key is printed once, on stdout. The database only keeps
its hash, so it can never be shown again.

Exit codes: 0 ok, 1 refused (e.g. unknown merchant, already revoked),
2 bad arguments (argparse).
"""

import argparse
import sys
import uuid
from collections.abc import Sequence

from sqlalchemy.orm import Session

from ledger.config import Settings, get_settings
from ledger.db.session import make_engine, make_session_factory
from ledger.services import api_keys
from ledger.services.errors import DomainError

SHOW_ONCE = "Store this API key now: it is shown only once and cannot be recovered."


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ledger.cli", description="Admin CLI for merchants and their API keys."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create-merchant", help="create a merchant account and its first API key")
    create_key = commands.add_parser("create-key", help="issue another API key for a merchant")
    create_key.add_argument("--merchant-id", type=uuid.UUID, required=True)
    revoke = commands.add_parser("revoke-key", help="revoke an API key (cannot be undone)")
    revoke.add_argument("--key-id", type=uuid.UUID, required=True)
    return parser


def _issued(key: api_keys.IssuedKey) -> list[str]:
    return [
        f"merchant_id: {key.merchant_id}",
        f"key_id:      {key.key_id}",
        f"api_key:     {key.plaintext}",
    ]


def _run(session: Session, args: argparse.Namespace) -> list[str]:
    """Do the work; return the lines to print once it has committed."""
    match args.command:
        case "create-merchant":
            return _issued(api_keys.create_merchant_with_key(session))
        case "create-key":
            return _issued(api_keys.create_key(session, args.merchant_id))
        case "revoke-key":
            key = api_keys.revoke_key(session, args.key_id)
            return [f"revoked {key.prefix}... (key_id {key.id}) at {key.revoked_at}"]
        case _:  # argparse only allows the commands above
            raise AssertionError(args.command)


def main(argv: Sequence[str] | None = None, settings: Settings | None = None) -> int:
    args = _parser().parse_args(argv)
    engine = make_engine((settings or get_settings()).database_url, pool_size=1, max_overflow=0)
    try:
        with make_session_factory(engine)() as session:
            try:
                with session.begin():
                    lines = _run(session, args)
            except DomainError as exc:
                print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
                return 1
    finally:
        engine.dispose()
    # Printed only after COMMIT: a key is never shown unless it was saved.
    print("\n".join(lines))
    if args.command != "revoke-key":
        print(SHOW_ONCE, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
