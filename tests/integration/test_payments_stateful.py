"""Stateful property test: random sequences of payment operations, real Postgres.

Hypothesis plays the role of a hostile merchant. It invents sequences of
authorize / capture / partial refund / full refund / void, deliberately
including moves that must fail (capturing a voided payment, refunding more
than is left, touching another merchant's payment, amounts of 0 or above
BIGINT). Every request goes through the real API (``TestClient``), so
validation, idempotency, row locks and the DB triggers are all in play.

Two kinds of checks:

- **After every request:** the response matches a tiny in-memory model of
  what *should* have happened (status code, error code, status,
  ``refunded_paise``). The model is deliberately dumb and written from the
  rules in ADR 0003 and the state machine table, not from the service code.
- **After every step (``@invariant``):** the ledger invariants in
  ``invariants.py`` hold in the database, and the DB agrees with the model.

When something fails, Hypothesis *shrinks* the sequence to a minimal one and
prints it as Python calls, e.g. ``state.authorize(amount=1)``,
``state.capture(pid=payments_0)``.

How hard it searches: the Hypothesis profile (``tests/hypothesis_profiles.py``).
"""

import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from hypothesis import given
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    MultipleResults,
    RuleBasedStateMachine,
    invariant,
    multiple,
    precondition,
    rule,
    run_state_machine_as_test,
)
from sqlalchemy import Engine, func, select

from ledger.api.schemas import BIGINT_MAX
from ledger.config import Settings
from ledger.main import create_app
from ledger.models import Payment
from ledger.services.state_machine import PaymentStatus
from tests.integration.conftest import create_customer, create_merchant
from tests.integration.invariants import assert_invariants
from tests.integration.payments_client import PaymentsClient

S = PaymentStatus
MAX_LIVE = 3
TERMINAL = frozenset({S.REFUNDED, S.VOIDED})
REFUNDABLE = frozenset({S.CAPTURED, S.PARTIALLY_REFUNDED})

# Any amount the API accepts, so Hypothesis also tries 1 and BIGINT max.
valid_amounts = st.integers(min_value=1, max_value=BIGINT_MAX)
invalid_amounts = st.one_of(
    st.integers(max_value=0),
    st.integers(min_value=BIGINT_MAX + 1),
    st.floats(allow_nan=False, allow_infinity=False),  # 100.0 too: amounts are strict ints
)


@dataclass(slots=True)
class Expected:
    """What the model believes about one payment."""

    amount: int
    status: PaymentStatus = S.AUTHORIZED
    refunded: int = 0
    moves: int = 1  # audit rows: authorize writes the first one

    @property
    def remaining(self) -> int:
        return self.amount - self.refunded


def error_code(resp: Response) -> str:
    return str(resp.json()["error"]["code"])


# Outcome tally, printed at the end (run with -s to see it). This is how we
# check the test is not vacuous: the success, 409, 422 and 404 branches must
# actually be reached, not just exist.
OUTCOMES: Counter[str] = Counter()


def record(resp: Response, outcome: str) -> None:
    last = resp.request.url.path.rsplit("/", 1)[-1]
    if resp.request.method == "GET":
        action = "get"
    elif last == "payments":
        action = "authorize"
    else:
        action = last
    OUTCOMES[f"{action}: {outcome}"] += 1


class PaymentsMachine(RuleBasedStateMachine):
    # Set by the test function: Hypothesis builds the machine itself, so
    # pytest fixtures can't be passed to __init__.
    client: ClassVar[TestClient]
    engine: ClassVar[Engine]

    payments = Bundle("payments")
    # Payments that were captured at some point. Without it, refunds rarely hit
    # a refundable payment: Hypothesis draws bundle items with a bias towards
    # the first ones, which are usually voided or refunded already. In early
    # runs, 1 call in 2,443 was a successful partial refund.
    captured = Bundle("captured")
    any_payment = st.one_of(captured, payments)

    def __init__(self) -> None:
        super().__init__()
        # Fresh accounts per example: isolation by new UUIDs (see conftest).
        self.merchant = create_merchant(self.engine)
        self.customer = create_customer(self.client, self.merchant)
        self.api = PaymentsClient(self.client, self.merchant)
        self.intruder = PaymentsClient(self.client, create_merchant(self.engine))
        self.model: dict[uuid.UUID, Expected] = {}

    # ------------------------------------------------------------ helpers

    def _expect_ok(self, resp: Response, pid: uuid.UUID, status: PaymentStatus) -> None:
        assert resp.status_code in (200, 201), resp.text
        record(resp, f"ok -> {status}")
        m = self.model[pid]
        m.status = status
        m.moves += 1
        body = resp.json()
        assert (body["status"], body["refunded_paise"], body["amount_paise"]) == (
            m.status,
            m.refunded,
            m.amount,
        ), body

    def _expect_error(self, resp: Response, status_code: int, code: str) -> None:
        assert (resp.status_code, error_code(resp)) == (status_code, code), resp.text
        record(resp, f"{status_code} {code}")

    def _live(self) -> list[uuid.UUID]:
        return [pid for pid, m in self.model.items() if m.status not in TERMINAL]

    def _refundable(self) -> list[uuid.UUID]:
        # In creation order (dict order), NOT sorted: payment ids are random
        # UUIDs, new on every replay. Hypothesis replays an example by
        # repeating its choices ("pick item 2"), so the list must come out in
        # the same order each time, or "item 2" is a different payment.
        return [pid for pid, m in self.model.items() if m.status in REFUNDABLE]

    # ------------------------------------------------------------ rules

    # At most MAX_LIVE payments that can still change (not refunded/voided).
    # Authorize needs no existing payment, so without a cap it took ~35% of
    # all steps: many payments with short histories. Fewer live payments =
    # longer histories (capture, several partial refunds, then a full one),
    # which is where bugs hide; a new one starts once the others are done.
    @precondition(lambda self: len(self._live()) < MAX_LIVE)
    @rule(target=payments, amount=valid_amounts)
    def authorize(self, amount: int) -> uuid.UUID:
        resp = self.api.authorize(self.customer, amount)
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert (body["status"], body["amount_paise"], body["refunded_paise"]) == (
            S.AUTHORIZED,
            amount,
            0,
        )
        record(resp, "ok -> authorized")
        pid = uuid.UUID(body["id"])
        self.model[pid] = Expected(amount)
        return pid

    @rule(target=captured, pid=payments)
    def capture(self, pid: uuid.UUID) -> MultipleResults[uuid.UUID]:
        resp = self.api.capture(pid)
        if self.model[pid].status is S.AUTHORIZED:
            self._expect_ok(resp, pid, S.CAPTURED)
            return multiple(pid)  # now refundable: add it to the `captured` bundle
        self._expect_error(resp, 409, "invalid_transition")
        return multiple()  # add nothing

    @rule(pid=payments)
    def void(self, pid: uuid.UUID) -> None:
        resp = self.api.void(pid)
        if self.model[pid].status is S.AUTHORIZED:
            self._expect_ok(resp, pid, S.VOIDED)
        else:
            self._expect_error(resp, 409, "invalid_transition")

    @rule(pid=any_payment, data=st.data())
    def refund_partial(self, pid: uuid.UUID, data: st.DataObject) -> None:
        m = self.model[pid]
        left = m.remaining
        # Aim at the interesting cases on purpose: less than what's left (the
        # path that most needs exercising, so it gets 3 of 5 draws), exactly
        # what's left (a full refund by amount), and more than that (422).
        branches = []
        if left >= 2:
            branches += ["below"] * 3
        if left >= 1:
            branches.append("exact")
        if left < BIGINT_MAX:  # above BIGINT max would be a 422 validation error instead
            branches.append("above")
        branch = data.draw(st.sampled_from(branches), label="refund branch")
        strategy = {
            "below": st.integers(min_value=1, max_value=left - 1),
            "exact": st.just(left),
            "above": st.integers(min_value=left + 1, max_value=BIGINT_MAX),
        }[branch]
        amount = data.draw(strategy, label="refund amount")

        resp = self.api.refund(pid, amount)
        if m.status not in REFUNDABLE:  # state is checked before the amount
            self._expect_error(resp, 409, "invalid_transition")
        elif amount > left:
            self._expect_error(resp, 422, "refund_exceeds_available")
        else:
            m.refunded += amount
            self._expect_ok(resp, pid, S.REFUNDED if amount == left else S.PARTIALLY_REFUNDED)

    @precondition(lambda self: self._refundable())
    @rule(data=st.data())
    def refund_partial_of_a_refundable_payment(self, data: st.DataObject) -> None:
        """The same rule, aimed only at payments that can be refunded right now.

        ``refund_partial`` above can pick any payment (so refunding a voided
        or refunded one is tested). In practice ``refund_full`` usually got to
        a captured payment first, so successful partial refunds were rare: 6
        in 2,313 calls. This rule makes them common.
        """
        pid = data.draw(st.sampled_from(self._refundable()), label="refundable payment")
        self.refund_partial(pid, data)

    @rule(pid=any_payment)
    def refund_full(self, pid: uuid.UUID) -> None:
        m = self.model[pid]
        resp = self.api.refund(pid)  # no amount = everything that's left
        if m.status in REFUNDABLE:
            m.refunded = m.amount
            self._expect_ok(resp, pid, S.REFUNDED)
        else:
            self._expect_error(resp, 409, "invalid_transition")

    @precondition(lambda self: self.model)  # see the docstring
    @rule(
        kind=st.sampled_from(["other_merchant", "unknown_payment"]),
        action=st.sampled_from(["capture", "void", "refund"]),
        data=st.data(),
    )
    def not_found(self, kind: str, action: str, data: st.DataObject) -> None:
        """Another merchant's payment, or one that doesn't exist: 404, nothing changes.

        Why one rule, only once a payment exists: Hypothesis spreads steps
        across the rules that can run, and sometimes turns most rules off
        for a whole example ("swarm testing"). Rules that need no payment
        then ran alone; in early runs they took half of all steps, and the
        refund paths (where the money logic is) were barely reached.
        """
        if kind == "other_merchant":
            pid = data.draw(st.sampled_from(list(self.model)), label="payment")  # creation order
            caller = self.intruder
            self._expect_error(caller.get(pid), 404, "not_found")
        else:
            pid, caller = uuid.uuid4(), self.api
        call: dict[str, Any] = {
            "capture": caller.capture,
            "void": caller.void,
            "refund": caller.refund,
        }
        self._expect_error(call[action](pid), 404, "not_found")
        # The model is unchanged; the invariant then checks the DB is too.

    # ------------------------------------------------------------ invariants

    @invariant()
    def ledger_invariants_hold_and_db_matches_model(self) -> None:
        snap = assert_invariants(self.engine, self.model.keys())
        for pid, m in self.model.items():
            row = snap.payments[pid]
            assert (row.status, row.refunded_paise, row.amount_paise) == (
                m.status,
                m.refunded,
                m.amount,
            ), f"payment {pid}: DB {row} but model {m}"
            assert len(snap.audit.get(pid, [])) == m.moves, f"payment {pid}: audit row count"

        with self.engine.connect() as conn:
            n = conn.scalar(
                select(func.count())
                .select_from(Payment)
                .where(Payment.merchant_id == self.merchant.id)
            )
        assert n == len(self.model), f"{n} payments in the DB, model expects {len(self.model)}"


def test_random_operation_sequences_keep_the_ledger_correct(
    client: TestClient, engine: Engine
) -> None:
    PaymentsMachine.client = client
    PaymentsMachine.engine = engine
    OUTCOMES.clear()
    # No settings passed: the loaded Hypothesis profile decides how hard to search.
    run_state_machine_as_test(PaymentsMachine)
    print(f"\n{sum(OUTCOMES.values())} checked API calls:")
    for outcome, n in sorted(OUTCOMES.items()):
        print(f"  {n:6}  {outcome}")


@pytest.fixture(scope="module")
def shared_client(database_url: str) -> Iterator[TestClient]:
    """One client for every generated input of a @given test.

    Hypothesis rejects function-scoped fixtures in @given tests, because they
    are NOT recreated per input. Sharing is safe here: each input creates its
    own accounts, and the client keeps no state between requests.
    """
    settings = Settings(database_url=database_url, rate_limit_enabled=False)
    with TestClient(create_app(settings)) as c:
        yield c


@given(amount=invalid_amounts)
def test_invalid_authorize_amounts_are_rejected_and_create_nothing(
    shared_client: TestClient, engine: Engine, amount: float
) -> None:
    """Bad input, not a state move, so it lives outside the state machine."""
    merchant = create_merchant(engine)
    api = PaymentsClient(shared_client, merchant)
    resp = api.authorize(create_customer(shared_client, merchant), amount)  # type: ignore[arg-type]
    assert (resp.status_code, error_code(resp)) == (422, "validation_error"), resp.text
    with engine.connect() as conn:
        n = conn.scalar(
            select(func.count()).select_from(Payment).where(Payment.merchant_id == merchant.id)
        )
    assert n == 0
