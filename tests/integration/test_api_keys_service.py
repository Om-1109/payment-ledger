"""services/api_keys.py against real Postgres: issue, look up, revoke."""

import threading
import time
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, event, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ledger.models import ApiKey, MerchantRateLimit
from ledger.ratelimit import BucketLimit
from ledger.services import api_keys as svc
from ledger.services.errors import DomainError, NotFound
from ledger.services.payments import InvalidAccount
from tests.integration.conftest import insert_account


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as s:
        yield s


def issue(session: Session) -> svc.IssuedKey:
    with session.begin():
        return svc.create_merchant_with_key(session)


def lookup(session: Session, plaintext: str) -> uuid.UUID | None:
    """The merchant that the key authenticates as, or None."""
    with session.begin():
        found = svc.authenticate(session, plaintext)
    return None if found is None else found.merchant_id


def revoke(session: Session, key_id: uuid.UUID) -> None:
    with session.begin():
        svc.revoke_key(session, key_id)


def test_new_merchant_key_finds_its_merchant(session: Session) -> None:
    key = issue(session)
    assert key.plaintext.startswith(key.prefix)
    assert lookup(session, key.plaintext) == key.merchant_id


def test_authenticate_says_which_key_and_gives_the_audit_actor(session: Session) -> None:
    key = issue(session)
    with session.begin():
        found = svc.authenticate(session, key.plaintext)
    assert found == svc.AuthenticatedMerchant(merchant_id=key.merchant_id, key_id=key.key_id)
    assert found.actor == f"api_key:{key.key_id}"


def test_the_plaintext_is_never_stored(session: Session, engine: Engine) -> None:
    key = issue(session)
    secret = key.plaintext[svc.DISPLAY_PREFIX_LENGTH :]
    with engine.connect() as conn:
        row = conn.execute(select(ApiKey.__table__).where(ApiKey.id == key.key_id)).one()
        # Search every column of the row, not just the ones we expect.
        assert all(secret not in str(value) for value in row)
        assert row.key_hash == svc.hash_key(key.plaintext)


def test_second_key_for_the_same_merchant(session: Session) -> None:
    first = issue(session)
    with session.begin():
        second = svc.create_key(session, first.merchant_id)
    assert second.plaintext != first.plaintext
    assert lookup(session, second.plaintext) == first.merchant_id
    assert lookup(session, first.plaintext) == first.merchant_id


def test_customer_accounts_cannot_get_keys(session: Session, engine: Engine) -> None:
    customer = insert_account(engine, "customer")
    with pytest.raises(InvalidAccount), session.begin():
        svc.create_key(session, customer)


def test_unknown_account_cannot_get_keys(session: Session) -> None:
    with pytest.raises(InvalidAccount), session.begin():
        svc.create_key(session, uuid.uuid4())


@pytest.mark.parametrize(
    "candidate",
    ["", "Bearer x", "sk_" + "a" * 43, svc.generate_key().plaintext],
    ids=["empty", "garbage", "well-formed-unknown", "valid-but-never-issued"],
)
def test_unknown_keys_find_nothing(session: Session, candidate: str) -> None:
    assert lookup(session, candidate) is None


def test_revoked_key_finds_nothing_and_others_still_work(session: Session) -> None:
    first = issue(session)
    with session.begin():
        second = svc.create_key(session, first.merchant_id)
    revoke(session, first.key_id)
    assert lookup(session, first.plaintext) is None
    assert lookup(session, second.plaintext) == first.merchant_id


def test_revoking_twice_is_a_conflict(session: Session) -> None:
    key = issue(session)
    revoke(session, key.key_id)
    with pytest.raises(svc.KeyAlreadyRevoked):
        revoke(session, key.key_id)


def test_revoking_an_unknown_key_is_not_found(session: Session) -> None:
    with pytest.raises(NotFound):
        revoke(session, uuid.uuid4())


def test_concurrent_revoke_waits_and_reports_already_revoked(
    session: Session, engine: Engine
) -> None:
    """Why revoke_key takes FOR UPDATE.

    Transaction A revokes the key but hasn't committed yet. B calls
    revoke_key at the same time.
    - With the lock, B waits for A, then reads the committed revoked_at and
      raises KeyAlreadyRevoked: a clean 409 for the caller.
    - Without it, B reads revoked_at = NULL (A isn't committed), its UPDATE
      then waits on A's row lock, and after A commits it hits the one-way
      trigger: a raw 23001 DB error instead.
    """
    key = issue(session)
    outcome: list[BaseException | None] = []
    b_pid: list[int] = []

    def b() -> None:
        with Session(engine) as s:
            try:
                with s.begin():
                    b_pid.append(s.scalar(text("SELECT pg_backend_pid()")) or 0)
                    svc.revoke_key(s, key.key_id)
                outcome.append(None)
            except (DomainError, DBAPIError) as exc:
                outcome.append(exc)

    with engine.connect() as a:
        a.execute(update(ApiKey).where(ApiKey.id == key.key_id).values(revoked_at=text("now()")))
        thread = threading.Thread(target=b)
        thread.start()
        # Wait until B is really blocked on a lock, so the race is not left to timing.
        deadline = time.monotonic() + 10
        while True:
            assert time.monotonic() < deadline, "B never blocked on A's row lock"
            if b_pid:
                waiting = a.scalar(
                    text("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :p"),
                    {"p": b_pid[0]},
                )
                if waiting:
                    break
            time.sleep(0.02)
        a.commit()
    thread.join(10)

    assert len(outcome) == 1
    assert isinstance(outcome[0], svc.KeyAlreadyRevoked), f"got {outcome[0]!r}"


# ------------------------------------------------------------------ rate-limit override (0006)


def set_limit(engine: Engine, merchant_id: uuid.UUID, burst: int, refill_per_min: int) -> None:
    with Session(engine) as s, s.begin():
        s.merge(
            MerchantRateLimit(merchant_id=merchant_id, burst=burst, refill_per_min=refill_per_min)
        )


def authenticated(session: Session, plaintext: str) -> svc.AuthenticatedMerchant:
    with session.begin():
        found = svc.authenticate(session, plaintext)
    assert found is not None
    return found


def test_no_override_means_the_global_default(session: Session) -> None:
    key = issue(session)
    assert authenticated(session, key.plaintext).rate_limit is None


def test_the_merchants_override_comes_with_the_key(session: Session, engine: Engine) -> None:
    key = issue(session)
    set_limit(engine, key.merchant_id, burst=10, refill_per_min=6)
    assert authenticated(session, key.plaintext).rate_limit == BucketLimit(10, 6)


def test_a_changed_override_is_seen_by_the_next_lookup(session: Session, engine: Engine) -> None:
    key = issue(session)
    set_limit(engine, key.merchant_id, burst=10, refill_per_min=6)
    set_limit(engine, key.merchant_id, burst=500, refill_per_min=60_000)  # looser is allowed
    assert authenticated(session, key.plaintext).rate_limit == BucketLimit(500, 60_000)


def test_another_merchants_override_is_not_applied(session: Session, engine: Engine) -> None:
    mine, other = issue(session), issue(session)
    set_limit(engine, other.merchant_id, burst=1, refill_per_min=1)
    assert authenticated(session, mine.plaintext).rate_limit is None


def test_every_key_of_the_merchant_gets_its_limit(session: Session, engine: Engine) -> None:
    """The limit belongs to the merchant, not the key (one bucket per merchant)."""
    first = issue(session)
    with session.begin():
        second = svc.create_key(session, first.merchant_id)
    set_limit(engine, first.merchant_id, burst=10, refill_per_min=6)
    assert authenticated(session, second.plaintext).rate_limit == BucketLimit(10, 6)


def test_the_override_costs_no_extra_query(session: Session, engine: Engine) -> None:
    """Auth runs on every request: the override must ride on the key lookup."""
    key = issue(session)
    set_limit(engine, key.merchant_id, burst=10, refill_per_min=6)
    statements: list[str] = []

    def record(conn: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        authenticated(session, key.plaintext)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1, statements
    assert "merchant_rate_limits" in selects[0]
