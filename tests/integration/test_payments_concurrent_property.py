"""Concurrent property test: random batches of payment operations, all at once.

The stateful test (``test_payments_stateful.py``) checks one request at a
time against a model. This one checks the rules when requests *race*.
Hypothesis draws a batch:

- 1-4 **target** payments (created first: even ones left authorized, odd
  ones captured), so the ops pile up on the same rows;
- 20-100 **ops**: authorize, capture, void, partial or full refund, GET,
  another merchant's capture, and **replays** (the same key and body as
  another op in the batch).

Every op gets its own thread and connection, and a barrier releases them
together against a real uvicorn server (``live_server.py``).

**We don't predict per-call results.** Which of two captures wins depends on
timing, so a model can't say in advance which one gets 200. Instead we check
things that hold in *every* order:

1. each reply is one of the outcomes allowed for its op (never a 5xx);
2. replies that share a key are byte-identical, and exactly one of them did
   the work. Two exceptions, both "nothing happened, retry", never stored:
   ``idempotency_key_in_progress`` (a replay waited more than 2 s for the
   key) and ``concurrency_conflict`` (a capture/void/refund waited more than
   the real 2 s ``payment_lock_timeout_ms`` for the payment row). A key whose
   every reply was one of those did nothing at all. Per target, at least one
   capture/void/refund must still get past the lock: the first to take it
   never waits;
3. a GET taken mid-storm is internally consistent (one snapshot);
4. the ledger invariants (``invariants.py``) hold for every payment touched;
5. replies agree with the DB: at most one capture/void wins per payment,
   one refund entry pair and one audit row per successful refund, and the
   successful refunds add up to ``refunded_paise``.

**Shrinking is less reliable here.** If a bug only shows up under a certain
interleaving, the same batch can pass on a rerun, and Hypothesis may stop
shrinking early or report a flaky failure. Keep the printed example and seed,
and rerun with a bigger profile (``HYPOTHESIS_PROFILE=dev`` or
``thorough``) to reproduce it.

Size: ``max_examples = concurrent_ops() // 60`` (60 = the mean batch size),
so ``ci`` runs about 300 ops and ``thorough`` about 10,000. Run with ``-s`` to
print the coverage tally (outcomes, batch sizes, target counts).
"""

import functools
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from enum import StrEnum

import httpx2
import pytest
from hypothesis import given, note, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, func, select

from ledger.invariants import Entry, PaymentRow, payment_problems
from ledger.models import EntryKind, Payment
from ledger.services.state_machine import PaymentStatus
from tests.hypothesis_profiles import concurrent_ops
from tests.integration.conftest import Merchant, create_customer, create_merchant
from tests.integration.invariants import assert_invariants
from tests.integration.live_server import TIMEOUT_S, Reply, serve, storm
from tests.integration.payments_client import PaymentsClient, new_key

S = PaymentStatus
# Every target payment. Small on purpose: Hypothesis favours small integers,
# so with 10,000 paise the partial refunds never used the amount up: in
# ~2,600 ops there was not one 422 (refund_exceeds_available) at all.
AMOUNT = 100
OPS_MIN, OPS_MAX = 20, 100
TARGETS_MIN, TARGETS_MAX = 1, 4
MEAN_OPS = (OPS_MIN + OPS_MAX) // 2
EXAMPLES = max(1, concurrent_ops() // MEAN_OPS)
# uvicorn runs sync endpoints on 40 threads. 40 connections means requests
# queue on row locks, not on pool checkout (whose timeout would show up as 500s).
POOL_SIZE = 40

IN_PROGRESS = "idempotency_key_in_progress"
CONFLICT = "concurrency_conflict"  # payment row lock wait > payment_lock_timeout_ms
RETRY_LATER = {IN_PROGRESS, CONFLICT}  # nothing happened, nothing stored
APP_LOCK_TIMEOUT_MS = 2_000  # the app default: this test runs with the real value


class Kind(StrEnum):
    CAPTURE = "capture"
    VOID = "void"
    REFUND = "refund"
    AUTHORIZE = "authorize"
    GET = "get"
    FOREIGN = "foreign_capture"  # another merchant tries to capture our payment


LOCKING = {Kind.CAPTURE, Kind.VOID, Kind.REFUND}  # wait on the payment row lock


@dataclass(frozen=True, slots=True)
class Op:
    kind: Kind
    target: int = 0  # index into the batch's target payments (unused by authorize)
    amount: int | None = None  # authorize amount, or refund amount (None = the rest)
    slot: int | None = None  # idempotency-key slot: same slot = same key. None for GET
    replay: bool = False


@dataclass(frozen=True, slots=True)
class Replay:
    """Drawn placeholder: becomes a copy of an earlier keyed op (same key, same body)."""

    of: int


@dataclass(frozen=True, slots=True)
class Batch:
    targets: int
    ops: tuple[Op, ...]


# ------------------------------------------------------------------ strategy


def _ops(targets: int) -> st.SearchStrategy[Op | Replay]:
    target = st.integers(0, targets - 1)
    return st.one_of(
        st.builds(Op, kind=st.just(Kind.CAPTURE), target=target),
        st.builds(Op, kind=st.just(Kind.VOID), target=target),
        st.builds(
            Op,
            kind=st.just(Kind.REFUND),
            target=target,
            # Up to the whole amount: a 422 needs a refund larger than what is left.
            amount=st.none() | st.integers(1, AMOUNT),
        ),
        st.builds(Op, kind=st.just(Kind.AUTHORIZE), amount=st.integers(1, AMOUNT)),
        st.builds(Op, kind=st.just(Kind.GET), target=target),
        st.builds(Op, kind=st.just(Kind.FOREIGN), target=target),
        st.builds(Replay, of=st.integers(0, OPS_MAX)),
    )


def resolve(drawn: list[Op | Replay]) -> tuple[Op, ...]:
    """Give each keyed op its own slot, and turn each Replay into a copy of one.

    A replay copies an earlier *original* (replaying a replay is the same
    thing). With nothing to copy yet, it becomes a GET.
    """
    ops: list[Op] = []
    for i, d in enumerate(drawn):
        if isinstance(d, Op):
            ops.append(d if d.kind is Kind.GET else replace(d, slot=i))
            continue
        originals = [o for o in ops if o.slot is not None and not o.replay]
        ops.append(
            replace(originals[d.of % len(originals)], replay=True) if originals else Op(Kind.GET)
        )
    return tuple(ops)


@st.composite
def batches(draw: st.DrawFn) -> Batch:
    targets = draw(st.integers(TARGETS_MIN, TARGETS_MAX))
    # The extra sampled_from makes the two extremes common. A plain integers()
    # drew 20-95 in a 33-batch run: the largest storm was never tried.
    size = draw(st.integers(OPS_MIN, OPS_MAX) | st.sampled_from([OPS_MIN, OPS_MAX]))
    drawn = draw(st.lists(_ops(targets), min_size=size, max_size=size))
    return Batch(targets, resolve(drawn))


# ------------------------------------------------------------------ running a batch


@dataclass(frozen=True, slots=True)
class World:
    """Fresh accounts, payments and keys for one batch (isolation by fresh UUIDs)."""

    merchant: Merchant
    other_merchant: Merchant
    customer: uuid.UUID
    targets: tuple[uuid.UUID, ...]
    keys: dict[int, str]  # slot -> Idempotency-Key

    def initially_captured(self, t: int) -> bool:
        return t % 2 == 1


def set_up(http: httpx2.Client, engine: Engine, batch: Batch) -> World:
    """Sequential setup, before the barrier."""
    merchant = create_merchant(engine)
    other = create_merchant(engine)
    customer = create_customer(http, merchant)
    me = PaymentsClient(http, merchant)
    targets: list[uuid.UUID] = []
    for t in range(batch.targets):
        resp = me.authorize(customer, AMOUNT)
        assert resp.status_code == 201, resp.text
        targets.append(uuid.UUID(resp.json()["id"]))
        if t % 2 == 1:
            resp = me.capture(targets[-1])
            assert resp.status_code == 200, resp.text
    keys = {op.slot: new_key() for op in batch.ops if op.slot is not None}
    return World(merchant, other, customer, tuple(targets), keys)


def send(world: World, op: Op, http: httpx2.Client) -> httpx2.Response:
    me = PaymentsClient(http, world.merchant)
    pid = world.targets[op.target]
    key = None if op.slot is None else world.keys[op.slot]
    match op.kind:
        case Kind.AUTHORIZE:
            assert op.amount is not None
            return me.authorize(world.customer, op.amount, key)
        case Kind.CAPTURE:
            return me.capture(pid, key)
        case Kind.VOID:
            return me.void(pid, key)
        case Kind.REFUND:
            return me.refund(pid, op.amount, key)
        case Kind.GET:
            return me.get(pid)
        case Kind.FOREIGN:
            return PaymentsClient(http, world.other_merchant).capture(pid, key)


# ------------------------------------------------------------------ checks

Outcome = tuple[int, str | None]  # (HTTP status, error code)

ALLOWED: dict[Kind, frozenset[Outcome]] = {
    Kind.AUTHORIZE: frozenset({(201, None)}),
    Kind.CAPTURE: frozenset({(200, None), (409, "invalid_transition")}),
    Kind.VOID: frozenset({(200, None), (409, "invalid_transition")}),
    Kind.REFUND: frozenset(
        {(200, None), (409, "invalid_transition"), (422, "refund_exceeds_available")}
    ),
    Kind.GET: frozenset({(200, None)}),
    Kind.FOREIGN: frozenset({(404, "not_found")}),
}

# Coverage tally, printed at the end (run with -s). It shows the test is not
# vacuous: the 409/422 branches, replays and both batch-size extremes happen.
OUTCOMES: Counter[str] = Counter()
SIZES: Counter[int] = Counter()
TARGET_COUNTS: Counter[int] = Counter()


def check_replies(batch: Batch, replies: list[Reply]) -> dict[int, tuple[Op, Reply]]:
    """Checks 1-3. Returns the one real outcome of each key slot."""
    shared = Counter(op.slot for op in batch.ops if op.slot is not None)
    for op, r in zip(batch.ops, replies, strict=True):
        outcome: Outcome = (r.status, r.code)
        OUTCOMES[f"{op.kind}{' (replay)' if op.replay else ''}: {r.status} {r.code or ''}"] += 1
        if r.status >= 400:
            assert set(r.json()) == {"error"} and set(r.json()["error"]) == {"code", "message"}
        allowed = ALLOWED[op.kind]
        if op.slot is not None and shared[op.slot] > 1:
            allowed |= {(409, IN_PROGRESS)}
        if op.kind in LOCKING:
            allowed |= {(409, CONFLICT)}
        assert outcome in allowed, f"{op} got {r.status} {r.content!r}"
        if op.kind is Kind.GET:
            check_get_is_consistent(r)

    groups: defaultdict[int, list[tuple[Op, Reply]]] = defaultdict(list)
    for op, r in zip(batch.ops, replies, strict=True):
        if op.slot is not None:
            groups[op.slot].append((op, r))
    real: dict[int, tuple[Op, Reply]] = {}
    for slot, group in groups.items():
        done = [(op, r) for op, r in group if r.code not in RETRY_LATER]
        if not done:
            # The key's owner gave up on the payment lock and rolled back (key
            # included); any replays then did the same, or waited too long.
            assert any(r.code == CONFLICT for _, r in group), (
                f"slot {slot}: every reply was {IN_PROGRESS}"
            )
            continue
        assert len({r.content for _, r in done}) == 1, f"slot {slot}: replays differ"
        assert [r.replayed for _, r in done].count("false") == 1, (
            f"slot {slot}: expected exactly one request to do the work, "
            f"got Idempotent-Replayed={[r.replayed for _, r in done]}"
        )
        real[slot] = done[0]

    # The first request to take a payment's row lock never waits, so at
    # least one per target gets past it, whatever the timeout.
    for t in {op.target for op in batch.ops if op.kind in LOCKING}:
        replies_t = [
            r
            for op, r in zip(batch.ops, replies, strict=True)
            if op.kind in LOCKING and op.target == t
        ]
        assert any(r.code not in RETRY_LATER for r in replies_t), (
            f"target {t}: no capture/void/refund got past the lock"
        )
    return real


def check_get_is_consistent(r: Reply) -> None:
    """A GET mid-storm must show one snapshot: e.g. never refunded_paise without its entries."""
    body = r.json()
    row = PaymentRow(
        id=uuid.UUID(body["id"]),
        merchant_id=uuid.UUID(body["merchant_id"]),
        customer_id=uuid.UUID(body["customer_id"]),
        amount_paise=body["amount_paise"],
        refunded_paise=body["refunded_paise"],
        status=S(body["status"]),
    )
    entries = [
        Entry(uuid.UUID(e["account_id"]), e["amount_paise"], EntryKind(e["kind"]))
        for e in body["entries"]
    ]
    found = payment_problems(row, entries)
    assert not found, f"inconsistent GET {body}: {found}"


def check_db(engine: Engine, world: World, real: dict[int, tuple[Op, Reply]]) -> None:
    """Checks 4-5: invariants, then replies vs. the DB."""
    created = [uuid.UUID(r.json()["id"]) for op, r in real.values() if op.kind is Kind.AUTHORIZE]
    snap = assert_invariants(engine, [*world.targets, *created])

    with engine.connect() as conn:
        n = conn.scalar(
            select(func.count()).select_from(Payment).where(Payment.customer_id == world.customer)
        )
    assert n == len(world.targets) + len(created), "authorize replies and DB disagree"

    for t, pid in enumerate(world.targets):
        wins = [
            op
            for op, r in real.values()
            if op.target == t and op.kind in (Kind.CAPTURE, Kind.VOID) and r.status == 200
        ]
        refunds = [
            op
            for op, r in real.values()
            if op.target == t and op.kind is Kind.REFUND and r.status == 200
        ]
        p = snap.payments[pid]
        ctx = f"target {t} ({p.status}, refunded {p.refunded_paise}): "

        assert len(wins) <= 1, ctx + f"{len(wins)} capture/void calls succeeded"
        refund_entries = [e for e in snap.entries.get(pid, []) if e.kind is EntryKind.REFUND]
        assert len(refund_entries) == 2 * len(refunds), ctx + "refund entries vs. 200 replies"
        if any(op.amount is None for op in refunds):  # a full refund took the rest
            assert p.refunded_paise == p.amount_paise, ctx + "full refund succeeded"
        else:
            expected = sum(op.amount or 0 for op in refunds)
            assert p.refunded_paise == expected, ctx + f"200 refunds add up to {expected}"
        setup_moves = 2 if world.initially_captured(t) else 1
        moves = len(snap.audit.get(pid, []))
        assert moves == setup_moves + len(wins) + len(refunds), ctx + f"{moves} audit rows"


# ------------------------------------------------------------------ the test


@pytest.fixture(scope="module")
def base_url(database_url: str) -> Iterator[str]:
    with serve(
        database_url, pool_size=POOL_SIZE, payment_lock_timeout_ms=APP_LOCK_TIMEOUT_MS
    ) as url:
        yield url


@pytest.fixture(scope="module")
def http(base_url: str) -> Iterator[httpx2.Client]:
    """For sequential setup only (the storm uses one client per thread)."""
    with httpx2.Client(base_url=base_url, timeout=TIMEOUT_S) as c:
        yield c


def test_concurrent_batches_keep_the_ledger_correct(
    base_url: str, http: httpx2.Client, engine: Engine
) -> None:
    for tally in (OUTCOMES, SIZES, TARGET_COUNTS):
        tally.clear()

    # Defined inside the test so it can use the module-scoped server: @given
    # tests can't take function-scoped fixtures, and this keeps the tally
    # printing after the last example.
    @settings(max_examples=EXAMPLES)
    @given(batch=batches())
    def run(batch: Batch) -> None:
        SIZES[len(batch.ops)] += 1
        TARGET_COUNTS[batch.targets] += 1
        world = set_up(http, engine, batch)
        note(f"targets: {world.targets}; merchant {world.merchant.id}")
        replies = storm(base_url, [functools.partial(send, world, op) for op in batch.ops])
        real = check_replies(batch, replies)
        check_db(engine, world, real)

    run()

    print(f"\n{sum(SIZES.values())} batches, {sum(n * c for n, c in SIZES.items())} ops")
    print(
        f"  batch size: min {min(SIZES)}, max {max(SIZES)} (range {OPS_MIN}-{OPS_MAX}); "
        f"{SIZES[OPS_MIN]} at {OPS_MIN}, {SIZES[OPS_MAX]} at {OPS_MAX}"
    )
    print(f"  targets per batch: {dict(sorted(TARGET_COUNTS.items()))}")
    for outcome, n in sorted(OUTCOMES.items()):
        print(f"  {n:6}  {outcome}")
