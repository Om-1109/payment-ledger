# Week 3 plan: property tests, API-key auth, Redis rate limiting, lock timeout

- **Status:** Week 3 done (steps 1–10).
- **Updated:** 2026-12-20
- **How we work** (CLAUDE.md): one step at a time. After each step: 3–5 bullets
  on what and why, a command to verify, a Conventional Commit message, then
  stop and wait for "next".
- **Not this week:** deploy, k6, Prometheus/Grafana (Week 4).

## Approved decisions

- **D1 Auth: merchant API keys, not JWT.** Callers are merchant servers, not
  browsers, so there is no login step for a JWT to come from. A key is checked
  against the DB on every request, so revoking it works straight away; a JWT
  stays valid until it expires unless we add a denylist, which is a DB lookup
  anyway. Keys: `sk_` + 32 random bytes, stored as sha256 (a fast hash is fine
  because the key is high-entropy, and it can be looked up by index), shown
  once when created. Recorded in ADR 0004.
- **D2 Who creates keys and merchants:** a CLI
  (`python -m ledger.cli create-merchant`) prints the merchant id and its key
  once. `POST /v1/accounts` (customers) needs auth.
  `GET /v1/accounts/{id}/balance` answers only for the caller's own merchant
  account; anything else is 404.
  - **Customer balances:** nobody can read them through the API after this
    change. A customer isn't owned by any merchant, so its balance includes
    payments to other merchants, and showing it would leak them. A merchant
    sees its own part through the entries in `GET /v1/payments/{id}`. Admin or
    customer-facing access: **planned**.
- **D3 Redis down: fail open,** with a ~50 ms timeout and a warning log. Rate
  limiting protects capacity, not correctness: Postgres already guarantees no
  double charge. Failing closed would turn a cache outage into a payments
  outage. Recorded in ADR 0005.
- **D4 Limits:** bucket of 20, refills 10/s, per merchant, set by env vars.
  GETs and idempotent replays count too. The 429 comes before the key claim,
  so it is never stored as an idempotent response.
- **D5 Audit invariant = a valid chain, not "latest row by time".** `at` is
  `now()`, the transaction *start* time, so under concurrency a later change
  can have an earlier `at`. Done in `tests/integration/invariants.py`.
- **D6 Lock timeout -> 409 `concurrency_conflict` + `Retry-After`,** kept as
  a DB error (55P03 through `classify_db_error`), never a `DomainError`.
  Otherwise the 409 would be stored on the idempotency key and every retry
  would replay it forever. As a DB error, the whole transaction rolls back
  (key included), so a retry runs for real.
- **D7 Order:** property tests first, as a safety net before the auth
  refactor. They call the API only through `tests/integration/payments_client.py`,
  so step 6 changes that one file.

## Steps

1. **Done.** Hypothesis profiles `ci` (default, 25×25), `dev` (50×50) and
   `thorough` (200×50 = 10,000 ops), chosen with `HYPOTHESIS_PROFILE`.
   `deadline=None` everywhere. `PaymentsClient` test helper. Concurrent op
   counts live in `CONCURRENT_OPS` (300 / 2,000 / 10,000).
2. **Done.** Stateful test `tests/integration/test_payments_stateful.py`: a
   model checks every response; after every step the invariants in
   `invariants.py` must hold (the 5 required ones, plus postings match
   ADR 0003) and the DB must match the model. The pure checker has unit tests
   (`tests/unit/test_invariants.py`). Run with `-s` to print the outcome tally.
3. **Done.** `tests/integration/test_payments_concurrent_property.py`; the
   server and storm helpers moved to `tests/integration/live_server.py`.
   Hypothesis draws 20–100 ops and 1–4 targets per batch (extremes boosted
   with `sampled_from`); `max_examples = concurrent_ops() // 60`. Target
   payments are 100 paise, because Hypothesis favours small integers and
   larger amounts never produced a 422. Original plan:
   **Concurrent property test.** Generate an op list (Hypothesis), fire it from
   threads at a real uvicorn server (reuse the pattern in `test_concurrency.py`),
   then `assert_invariants` on every payment touched. Size from
   `concurrent_ops()`: `ci` 300, `thorough` 10,000. Don't predict per-call
   results (the order is nondeterministic); check only that each response is
   one of the allowed outcomes, then the invariants. The test app needs a
   bigger DB pool. Note in the docs that shrinking is less reliable when the
   outcome depends on timing.
4. **Done.** Recorded in `docs/testing-demos.md`. Both bugs were caught.
   Correction: bug A is *not* caught only by the invariant; three Week 2
   example tests catch it too. Original plan:
   **Bug demo, not committed.** Make a full refund post the whole amount
   instead of what's left. Entries still balance and the CHECKs pass, so only
   the invariant catches it. Show the shrunk failing example, restore the
   code, and record the output in the docs. Optionally also remove `FOR UPDATE`
   and show the concurrent test failing.
5. **Done.** ADR 0004; migration 0005 with a one-way revoke trigger; model;
   `services/api_keys.py`; CLI `create-merchant | create-key | revoke-key`
   (output printed only after COMMIT); tests incl. a concurrent-revoke test
   shown to fail without `FOR UPDATE`. Dev DB round trip + `alembic check`
   clean. Original plan:
   **ADR 0004 + migration 0005 `api_keys`** (id, merchant_id FK, prefix,
   key_hash UNIQUE, created_at, revoked_at) + model + CLI + tests.
   Run a downgrade/upgrade round trip and `alembic check`.
6. **Done.** `api/auth.py` on whole routers, in its own read-only transaction
   (CLAUDE.md rule reworded). Actor `api_key:<key_id>`. `POST /v1/accounts`
   only creates customers. `services/accounts.create_account()` no longer
   commits, and balance 404 is a `NotFound` (was `HTTPException`). A guard
   test walks the OpenAPI schema; shown to fail when a router's auth is
   removed. Original plan:
   **Bearer auth dependency.** Take `merchant_id` out of bodies and the GET
   query. Missing or wrong key -> 401 + `WWW-Authenticate: Bearer`, in our
   error shape. The actor comes from the key. Update `PaymentsClient` and all
   tests. Another merchant's payment stays 404. D2 rules for `/v1/accounts`.
7. **Done.** `src/ledger/ratelimit.py` (Lua, Redis `TIME`, integer
   micro-tokens), `make_redis()` with 50 ms timeouts and retries off (redis-py
   6+ retries 3x by default). Timing tests take their bounds from Redis
   `TIME`, so a slow runner can't make them flaky (10/10 normal, 5/5 with all
   cores busy). A naive GET/SET bucket let 100/100 parallel requests through
   a 20-token bucket (demo, not committed). Original plan:
   **Redis + token bucket.** Redis in docker-compose (localhost only); settings
   + `.env.example`; a Lua token bucket that uses Redis `TIME` (no clock skew
   between app servers), atomic. Tests with Testcontainers Redis: burst,
   refill, atomic under parallel calls. Commit `uv.lock`.
8. **Done.** `api/ratelimit.py` on both `/v1` routers; `RateLimited` -> 429
   + `Retry-After`; fail open with a throttled warning; `RATE_LIMIT_ENABLED`;
   ADR 0005. Changes from the plan: (a) the route-walking guard test uses a
   bucket that always refuses instead of "burst 1, second request": with a
   real bucket, a token can refill between the two requests on a slow
   runner. (b) The first warning has no "0 suppressed" suffix. (c) Found and
   fixed: `alembic/env.py`'s `fileConfig()` disabled every existing
   `ledger.*` logger in the test session (migrations run in-process), so no
   test could see app logs; now `disable_existing_loggers=False`. Proof runs
   (not committed): fail closed -> the fail-open tests fail with 500s; limit
   removed from the accounts router -> the guard test fails. Original plan:
   **Hook up rate limiting:** after auth, before the DB transaction. 429 +
   `Retry-After` computed from the bucket. Fail-open path tested by stopping
   Redis or pointing at a dead port. Turn the limit off or raise it for the
   property and concurrency tests. Write ADR 0005.

   **Detailed plan (approved decision included):**

   1. **Where:** dependency `enforce_rate_limit` in `api/ratelimit.py`, on
      both `/v1` routers right after `REQUIRE_MERCHANT`. It depends on
      `MerchantDep`, so it always runs after auth whatever the listing
      order. Request order: **auth -> rate limit -> body validation -> write
      transaction.** Runs before the handler, so a 429 never claims or
      stores an idempotency key (D4). GETs, replays and invalid bodies count
      (D4). `/health` is not limited.
   2. **Key:** one bucket per **merchant** (`merchant_id`, not per API key,
      so rotating keys doesn't give a second bucket). Uses step 7's
      `TokenBucket`.
   3. **429:** new `RateLimited` DomainError, code `rate_limited`, mapped to
      429, with `Retry-After` = `decision.retry_after_s` (whole seconds,
      rounded up, >= 1) through the existing `ErrorSpec.retry_after_s`. Our
      one error shape.
   4. **Fail open (D3):** any `redis.RedisError` -> request allowed, warning
      logged with the exception type. Only Redis errors are caught; our own
      bugs still surface as 500. Worst added latency during an outage
      ~50 ms (step 7 timeouts, no retries).
      - **Decision: throttle the warning** to at most **one per 10 s per
        process**, and the next warning says **how many were suppressed**
        since the last one (e.g. "Redis unavailable, rate limit not
        applied (TimeoutError); 1,234 similar warnings suppressed in the
        last 10 s"). Test: many failures in a row -> 1 warning; after the
        window, the next warning carries the suppressed count. Use an
        injectable clock (or a monotonic-time parameter) so the test
        doesn't sleep 10 s. Thread-safe (sync endpoints run on a thread
        pool): guard the counter and timestamp with a lock.
   5. **Wiring:** `create_app` builds the Redis client and bucket in the
      lifespan, stores them on `app.state`, closes the client on shutdown.
      New setting `RATE_LIMIT_ENABLED` (default **true**, add to
      `.env.example`); false = no client, no Redis calls.
   6. **Tests independent of Redis by default:** the `client` fixture and
      `live_server.serve()` set `rate_limit_enabled=False`, so existing
      tests never depend on a Redis at localhost:6379 or log fail-open
      warnings (this also covers "turn the limit off for the property and
      concurrency tests"). Rate-limit tests turn it on against the
      Testcontainers Redis.
   7. **New tests** (`test_rate_limit_api.py`, burst 3, refill 1/s):
      - 3 OK then 429 + `Retry-After: 1`, our error shape; GETs and replays
        count;
      - a 429 stores no idempotency key; after sleeping `Retry-After` the
        same key runs for real (`Idempotent-Replayed: false`). Sleeping the
        header value is enough because it is rounded up from the bucket's
        own wait;
      - one merchant's empty bucket doesn't affect another;
      - `/health` and 401s don't touch any bucket;
      - guard test walking the OpenAPI schema (like step 6): burst 1, the
        second request to every route must be 429;
      - fail open against a dead port and against step 7's
        accepts-but-never-answers server (move it to a shared test helper):
        requests succeed, warning logged (throttled as in item 4), latency
        bounded (generous bound; success is the real proof);
      - disabled + dead port: no warnings, no Redis calls.
   8. **Proof the fail-open test works** (not committed): temporarily fail
      *closed* (re-raise) and show the fail-open tests failing.
   9. **ADR 0005 (`docs/decisions/0005-rate-limiting.md`):** token bucket vs
      fixed window vs sliding log; Redis vs in-process (in-process can't
      share limits across app servers); per merchant vs per key vs per IP;
      **fail open vs closed** (cost: no limit during a Redis outage, a flood
      reaches Postgres; correctness still holds, capacity doesn't); the
      throttled warning; why the limit runs after auth, and the known risk
      that bad-key floods still hit the DB (per-IP limits **planned**);
      `RateLimit-*` headers on successful responses **planned**.
   10. **Docs:** design.md request lifecycle + error table (429), its
       "Rate limiting" section from "planned" to enforced; README (429,
       `Retry-After`, the setting); CLAUDE.md (new routers get both
       dependencies; test apps run with the limiter off); this file:
       step 8 done.

   **Verify:** `make check`; a curl burst against `make run` (21st request
   gets 429); `docker compose stop redis` -> requests still succeed with a
   (throttled) warning in the log; `docker compose start redis`.

   **Commit:** `feat(ratelimit): enforce per-merchant rate limit (429 + Retry-After, fail open) (ADR 0005)`
9. **Done.** `services/locking.local_lock_timeout()` (shared with the
   idempotency claim) around `_lock_payment()`'s `FOR UPDATE`; 55P03 stays a
   DB error -> 409 `concurrency_conflict` + `Retry-After: 1`, key rolled back.
   `test_payment_lock_timeout.py` (capture/void/refund) and a scoping test.
   Found and fixed: the old service lock test held the lock on a connection
   in its own thread, so without the timeout it *hung*; both tests now use
   `row_lock.row_locked()` (holder thread, lets go after 10 s) and *fail*
   instead (checked: 4 failures, no hang). The property test's new
   `concurrency_conflict` branch never ran at 2 s under `ci`; with 1 ms
   (checked by hand) it produced 106 conflicts and passed. Original plan:
   **Payment lock timeout:** `PAYMENT_LOCK_TIMEOUT_MS` (default 2000), set with
   SET LOCAL just before `_lock_payment()`. Test: another transaction holds the
   row -> quick 409 + Retry-After, and the key isn't stored (a retry runs).
   Show that the test hangs or fails without the timeout.

   **Detailed plan (approved, including the concurrency-test timeouts):**

   1. **Setting:** `payment_lock_timeout_ms` (default 2000, 1–30,000) in
      `Settings` and `.env.example`.
   2. **Plumbing:** `_run()` passes it to `svc.capture/void/refund(...,
      lock_timeout_ms=...)` -> `_lock_payment()`. Required keyword, so a new
      caller can't forget it. A plain int: services stay HTTP-free.
   3. **Scoped to that one lock wait:** `set_config('lock_timeout', ...,
      is_local=true)`, the `FOR UPDATE`, then restore the previous value: the
      pattern `_claim()` already uses, pulled into one helper
      `local_lock_timeout(session, ms)` used by both. Restoring keeps later
      waits in the transaction (FK key-share locks, the deferred trigger) off
      a deadline nobody chose for them. Not `statement_timeout`: that would
      also cancel queries that are merely slow; `lock_timeout` counts only
      time spent waiting for a lock.
   4. **Error path (D6), no change to `errors.py`:** 55P03 is not caught. It
      leaves the savepoint as a `DBAPIError`, the whole transaction rolls
      back (idempotency key included), and `classify_db_error` already maps
      it to 409 `concurrency_conflict` + `Retry-After: 1`. Never stored; a
      retry with the same key runs for real.
   5. **New tests** (`test_payment_lock_timeout.py`, app with a 200 ms
      timeout), for capture, void and refund: another connection holds
      `FOR UPDATE` on the payment -> 409 `concurrency_conflict` +
      `Retry-After: 1`; it took >= 200 ms (it really waited) and less than a
      generous bound; no key row, no ledger entries, no audit row, status
      unchanged; after the holder releases, the same key succeeds
      (`Idempotent-Replayed: false`). A timer releases the holder after 10 s,
      so without the timeout the test fails (200 after ~10 s) instead of
      hanging. Scoping: `SHOW lock_timeout` after the lock returns the
      previous value.
   6. **Existing tests:** `test_capture_waits_for_the_payment_row_lock`
      passes `lock_timeout_ms=200` instead of its own `SET LOCAL` (the
      service now overrides it). The 7 service call sites get the argument.
   7. **Concurrency tests:** `live_server.serve()` takes
      `payment_lock_timeout_ms`, default 30 s: `test_concurrency.py` is about
      who wins a race, so it keeps its exact counts. The concurrent property
      test runs with the real 2 s default and accepts
      `(409, concurrency_conflict)` (nothing happened, retry). All invariants
      must still hold, and at least one request per target must have done
      real work, as already done for `idempotency_key_in_progress`.
   8. **Proof (not committed):** remove the `set_config` and show the new
      tests failing as in item 5.
   9. **Docs:** design.md §10 "Planned: lock timeout" -> built and tested
      (§7 already lists 55P03); README; CLAUDE.md locking rule (pass
      `lock_timeout_ms`); ADR 0002's lock-order note if needed; this file.

   **Verify:** `make check`; by hand: in `psql`, `BEGIN; SELECT ... FROM
   payments WHERE id = '<id>' FOR UPDATE;`, curl a capture -> 409 after
   ~2 s; `ROLLBACK`, retry with the same key -> 200.

   **Commit:** `feat(payments): time out waiting for the payment row lock (409 + Retry-After)`
10. **Done.** design.md: status, "what exists today", §11 now covers the
    invariants, the stateful test, profiles, the guard tests, and the
    recorded `thorough` run (10,411 sequential + 10,541 concurrent ops,
    6 min 5 s, all passed; no retryable 409s at the real 2 s timeout).
    README: what the tests prove (property tests, auth/rate-limit/lock
    timeout), the `thorough` command, links to the testing demos. Checked
    claims against the code (strict ints incl. `true`, 2^53 + 1, 20
    state-machine pairs, CI on push + PR). Original plan:
    **Docs:** design.md, README, CLAUDE.md, claiming only what tests prove.
    Record a `HYPOTHESIS_PROFILE=thorough` run (counts and time).

## Lessons from steps 1–4 (keep in mind)

- Hypothesis replays an example by repeating its choices. Anything picked with
  `sampled_from` must come out in the same order every run: use creation
  order, never sort by random UUIDs (`FlakyStrategyDefinition`).
- `@given` tests can't use function-scoped fixtures (health check). Use a
  module-scoped fixture when sharing is safe.
- Hypothesis only reports statistics for `@given` tests, not for
  `run_state_machine_as_test`. Check coverage with our own outcome tally.
- Swarm testing and the bias towards the first items in a bundle can starve
  rules. Check the tally after changing the rules.
- Hypothesis favours small integers and doesn't promise to hit the ends of a
  range. If a branch needs a big value, scale the scenario down (100-paise
  payments) or add the ends explicitly (`| st.sampled_from([lo, hi])`).
- Under concurrency, Hypothesis shrinks poorly (39–100 ops kept, or
  `FlakyFailure`): the bug needs many racing requests, and removing some
  changes the timing. Read the violation messages, not the example.
- Before a "does the test catch it" run, clear `.hypothesis/`, or a saved
  failure is replayed first and the result says nothing about detection.

## Risks

- Auth runs before rate limiting, so floods of bad keys still hit the DB.
  Per-IP limits are **planned**.
- 10,000 concurrent ops need a bigger pool and the rate limit off in the test app.
