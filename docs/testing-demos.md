# Planted-bug demos: do the tests catch real bugs?

A test suite that has never failed proves little. Here we planted two bugs
on purpose, ran the tests, recorded what failed, and then restored the code.
**None of the bugs were committed.** Recorded on 2026-12-20 (Week 3 step 4)
with the `ci` Hypothesis profile unless stated. Everything below was observed
in those runs. Run-to-run details (op counts, times) will differ.

## Bug A: a full refund posts the whole amount, not what's left

```diff
     _post(
         session,
         payment,
         EntryKind.REFUND,
         debit=payment.merchant_id,
         credit=payment.customer_id,
-        amount=requested,
+        amount=payment.amount_paise if action is PaymentAction.REFUND_FULL else requested,
     )
     payment.refunded_paise += requested
```

Why it is sneaky: both legs are still posted, so the entries sum to 0 and
the deferred trigger is happy. `refunded_paise` is still correct, so the
`refunded_paise <= amount_paise` CHECK passes too. Yet after a partial refund,
the "refund the rest" call pays the customer the *whole* amount again. A full
refund straight after capture is unaffected (then what's left = the amount).

**What failed (full suite, 4 of 294 tests, 140 s):**

- `test_payments_stateful.py::test_random_operation_sequences_keep_the_ledger_correct`
  (property test: invariant 2, "refund entries = `refunded_paise`");
- `test_payments_api.py::TestRefund::test_partial_then_rest` (example test);
- `test_payments_service.py::test_partial_then_partial_then_rest` (example test);
- `test_concurrency.py::test_parallel_partial_refunds_never_exceed_the_captured_amount[1000-50-refunded]`
  (the 50th refund takes "the rest": refund legs summed to 99,000, not 50,000).

So the Week 3 plan's guess that "only the invariant catches it" was
**wrong**: three example tests written in Week 2 catch it too. The property
tests' extra value is the shrunk example, and that they found the bug
without anyone writing this scenario down.

The concurrent property test **passed** in that full-suite run. In a
separate run it failed (details below). With only ~5 batches under `ci`, it
reaches "partial refund, then refund the rest" only sometimes.

**Shrunk example, stateful test:**

```
AssertionError: 1 invariant violation(s):
payment bdccca12-…: refunded_paise=2 but refund entries credit the customer 3 and debit the merchant 3

state = PaymentsMachine()
payments_0 = state.authorize(amount=2)
state.refund_partial(data=data(...), pid=payments_0)          # 409: not captured yet
(captured_0,) = state.capture(pid=payments_0)
state.refund_partial_of_a_refundable_payment(data=data(...))   # refund 1 of 2
state.refund_partial_of_a_refundable_payment(data=data(...))   # branch 'exact': refund the last 1
state.teardown()
```

Read it as: a 2-paise payment, refund 1, then refund the remaining 1, and the
customer is credited 1 + 2 = 3. The step that does nothing (a refund before
capture, which gets 409) is left over from shrinking. Hypothesis didn't
remove it, but it doesn't hide the bug.

**Concurrent property test:** caught it in a separate `ci` run (314 s,
mostly shrinking). Shrinking stopped at **1 target, 39 ops: 37 captures, 1
partial refund of 1 paise, 1 full refund** and reported
`FlakyFailure: ... produces unreliable results: Failed on the first call but did not on a subsequent one`.
The violation was `refunded_paise=100 but refund entries credit the customer 101`.
The captures can't be shrunk away. The target starts authorized, so a capture
has to win the race before either refund can succeed. With fewer captures the
refunds usually arrive first, get 409, and the bug stays hidden.

## Bug B: no row lock (`FOR UPDATE` removed)

```diff
     payment = session.scalars(
         select(Payment)
         .where(Payment.id == payment_id, Payment.merchant_id == merchant_id)
-        .with_for_update()
+        # .with_for_update()
         .execution_options(populate_existing=True)
     ).one_or_none()
```

Without the lock, two requests can both read "authorized" and both capture,
or two refunds can both read the same `refunded_paise` (a lost update).

**`test_concurrency.py`:** 4 of 6 tests fail.

- 100 captures with different keys: `{200: 20, 409: 80}` instead of
  `{200: 1, 409: 99}`. Twenty requests captured the same payment.
- Capture vs. void: the same 20 winners instead of 1.
- Parallel partial refunds: 100 succeeded instead of 50 (and instead of 71).

The two same-key tests still pass: the idempotency key's unique index
serializes them, so they never reach the payment row at the same time.

**Concurrent property test:** caught it in **3 of 3** fresh `ci` runs (the
Hypothesis example database was cleared before each, so no run replayed an
earlier failure). Shrinking was poor every time:

| Run | Time | Result |
|---|---|---|
| 1 | 17 s | No example: `FlakyFailure: Inconsistent results from replaying a test case!` (3 different errors on replay) |
| 2 | 322 s | Shrunk to 1 target, 73 ops: 72 captures, 1 full refund |
| 3 | 234 s | "Shrunk" to 1 target, 100 ops (the maximum): 98 captures, 1 full refund, 1 void |

What the failures said (from run 1's three replays):

- `status captured but capture entries are [(customer, -100), (customer, -100), …]`:
  the customer was charged many times for one payment;
- `audit: broken chain: captured is followed by a move from authorized`,
  repeated: many audit rows each claim to have moved the payment out of
  "authorized";
- `refunded_paise=68 but refund entries credit the customer 127`: a lost
  update on `refunded_paise`;
- one refund got `409 constraint_violation`, which is not an allowed
  outcome. A database constraint rejected one of the racing writes. Which
  constraint was not investigated.

Two more attempts at run 3 errored before any test code ran: Testcontainers
couldn't start (once Postgres connection refused, once the Ryuk reaper
connection refused). That's a local WSL2 Docker flake, not a test result,
so those attempts are not counted.

## What this shows

- **Both bugs were caught**, bug A by the property tests and by three example
  tests, bug B by the concurrency example tests and by the concurrent
  property test in every run.
- **Shrinking works well when the order is fixed.** The stateful test gave a
  readable 5-call example for bug A.
- **Shrinking works poorly under concurrency.** Removing ops changes the
  timing, and the bug needs a crowd (many captures racing) to show up.
  Hypothesis kept 39–100 ops or gave up with `FlakyFailure`. When the
  concurrent test fails, read the *violation messages*, not the example: they
  name the payment and the broken rule.
- **The concurrent test is probabilistic under `ci`** (~5 batches). It caught
  bug B every time but bug A only sometimes. The `dev`/`thorough` profiles
  and the saved example database (which replays a failure first) make a
  repeat far more likely.
