"""Admin CLI: merchants, their API keys (ADR 0004) and rate limits, and a ledger check.

    python -m ledger.cli create-merchant
    python -m ledger.cli create-key --merchant-id <uuid>
    python -m ledger.cli revoke-key --key-id <uuid>
    python -m ledger.cli set-rate-limit --merchant-id <uuid> --burst N --refill-per-min N
    python -m ledger.cli clear-rate-limit --merchant-id <uuid>
    python -m ledger.cli check-invariants [--merchant-id <uuid>] [--batch-size N]

Reads DATABASE_URL from the environment / .env, like the app. Each command is
one transaction. A new key is printed once, on stdout. The database only keeps
its hash, so it can never be shown again.

``set-rate-limit`` gives one merchant its own token bucket (burst, refill
per minute), looser or stricter than the global RATE_LIMIT_* default;
``clear-rate-limit`` puts it back on the default. Both apply from the next
request. Only here, never through the API.

``check-invariants`` is read-only: it checks every payment (or one merchant's)
against ``ledger.invariants`` in one REPEATABLE READ snapshot, plus the sum of
the whole ledger, and prints the first 25 violations.

Exit codes: 0 ok, 1 refused (e.g. unknown merchant, already revoked) or
invariant violations found, 2 bad arguments (argparse).
"""

import argparse
import sys
import uuid
from collections.abc import Sequence

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from ledger.config import Settings, get_settings
from ledger.db.session import make_engine, make_session_factory
from ledger.invariants import check_all
from ledger.models.merchant_rate_limit import MAX_BURST, MAX_REFILL_PER_MIN
from ledger.ratelimit import BucketLimit
from ledger.services import api_keys, rate_limits
from ledger.services.errors import DomainError

SHOW_ONCE = "Store this API key now: it is shown only once and cannot be recovered."


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ledger.cli",
        description="Admin CLI for merchants, their API keys and ledger checks.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create-merchant", help="create a merchant account and its first API key")
    create_key = commands.add_parser("create-key", help="issue another API key for a merchant")
    create_key.add_argument("--merchant-id", type=uuid.UUID, required=True)
    revoke = commands.add_parser("revoke-key", help="revoke an API key (cannot be undone)")
    revoke.add_argument("--key-id", type=uuid.UUID, required=True)
    set_limit = commands.add_parser(
        "set-rate-limit", help="give a merchant its own rate limit (replaces any earlier one)"
    )
    set_limit.add_argument("--merchant-id", type=uuid.UUID, required=True)
    set_limit.add_argument(
        "--burst", type=_positive_int, required=True, help=f"bucket size, 1..{MAX_BURST}"
    )
    set_limit.add_argument(
        "--refill-per-min",
        type=_positive_int,
        required=True,
        help=f"tokens added per minute, 1..{MAX_REFILL_PER_MIN}",
    )
    clear_limit = commands.add_parser(
        "clear-rate-limit", help="put a merchant back on the global default rate limit"
    )
    clear_limit.add_argument("--merchant-id", type=uuid.UUID, required=True)
    check = commands.add_parser(
        "check-invariants", help="check every payment and the ledger sum (read-only)"
    )
    check.add_argument("--merchant-id", type=uuid.UUID, help="only this merchant's payments")
    check.add_argument("--batch-size", type=_positive_int, default=1000)
    return parser


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _check_invariants(engine: Engine, args: argparse.Namespace) -> int:
    report = check_all(engine, merchant_id=args.merchant_id, batch_size=args.batch_size)
    scope = f"merchant {args.merchant_id}" if args.merchant_id else "all merchants"
    print(f"checked {report.payments_checked} payments ({scope}) and the ledger sum")
    for problem in report.problems:
        print(f"  {problem}")
    if report.ok:
        print("ok: no invariant violations")
        return 0
    shown = len(report.problems)
    more = f" (first {shown} shown)" if shown < report.problem_count else ""
    print(f"FAIL: {report.problem_count} invariant violation(s){more}")
    return 1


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
        case "set-rate-limit":
            row = rate_limits.set_rate_limit(
                session, args.merchant_id, BucketLimit(args.burst, args.refill_per_min)
            )
            return [
                f"merchant_id:    {row.merchant_id}",
                f"burst:          {row.burst}",
                f"refill_per_min: {row.refill_per_min}",
                f"updated_at:     {row.updated_at}",
            ]
        case "clear-rate-limit":
            if rate_limits.clear_rate_limit(session, args.merchant_id):
                return [f"merchant {args.merchant_id} is back on the global default rate limit"]
            return [f"merchant {args.merchant_id} had no override: already on the global default"]
        case _:  # argparse only allows the commands above
            raise AssertionError(args.command)


def main(argv: Sequence[str] | None = None, settings: Settings | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "set-rate-limit":
        try:  # the same bounds as the database's CHECKs, as an argument error (exit 2)
            BucketLimit(args.burst, args.refill_per_min)
        except ValueError as exc:
            parser.error(str(exc))
    engine = make_engine((settings or get_settings()).database_url, pool_size=1, max_overflow=0)
    if args.command == "check-invariants":
        try:
            return _check_invariants(engine, args)
        finally:
            engine.dispose()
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
    if args.command in ("create-merchant", "create-key"):
        print(SHOW_ONCE, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
