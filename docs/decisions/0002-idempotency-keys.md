# ADR 0002: Idempotency keys claimed inside the request's own transaction

- **Status:** Accepted
- **Date:** 2026-12-19

## Context

- Merchants retry. A request can time out after the server committed it, and
  the client can't tell "failed" from "succeeded, but the reply was lost". So
  it sends the same request again.
- Without protection, each retry is a new payment, capture or refund. That
  is exactly the double charge this project exists to prevent.
- Retries are often **concurrent**: a client that times out after 1 s may
  retry while the first attempt is still running, and a buggy client may fire
  many copies at once.
- Requirements we set for Week 2:
  1. Same key + same request -> the stored response; the work is not repeated.
  2. Same key + different request -> 422.
  3. Same key while the first request is still running -> 409.
  4. This must hold under heavy concurrency (tested with 100 parallel copies).

## Options considered

### Check in application code ("does this key exist?")

- Read the key; if absent, do the work and insert it.
- **Rejected:** two requests can both read "absent" before either inserts.
  Both do the work. Only the database can make "check and claim" one step.

### A. Claim the key in the request's own transaction; duplicates wait briefly (chosen)

- First statement of the request's transaction:
  `INSERT INTO idempotency_keys ... ON CONFLICT (merchant_id, key) DO NOTHING RETURNING id`,
  with `lock_timeout` = 2 s (setting `IDEMPOTENCY_WAIT_MS`).
- The work, the stored response and the key row commit **together**.
- A duplicate's INSERT hits the unique index entry of the uncommitted row,
  and Postgres makes it **wait** for the first transaction to finish:
  - first commits -> the duplicate's INSERT does nothing; it reads the
    committed row and replays the stored response;
  - first rolls back (error, crash) -> the row is gone; the duplicate's
    INSERT succeeds and it does the work itself;
  - still waiting after 2 s -> `55P03 lock_not_available` -> **409**
    `idempotency_key_in_progress`.

### B. Commit a "locked" key row first; duplicates get 409 at once

- Transaction 1: insert the key with `locked_at = now()`, commit.
  Transaction 2: do the work, store the response, clear the lock.
  A duplicate sees a locked row and gets **409 immediately**.
- This is close to what large payment APIs describe publicly.
- **Pros:** no request ever holds a database connection while waiting;
  "in progress" is visible to other tools as a row.
- **Cons, and why we didn't pick it:**
  - **Stuck keys.** If the process dies between transaction 1 and the end of
    transaction 2, the key stays locked forever. It needs a stale-lock rule
    ("locked for more than N seconds -> take it over"). Picking N is a
    trade-off between availability (small N) and running the work twice
    (N shorter than a slow request).
  - **Two transactions per request**, which breaks our "one transaction per
    request" rule and opens a window where the key is committed but the work
    is not.
  - **Worse for honest retries:** a client that retries 100 ms after a
    timeout gets 409 and must retry again, instead of simply getting the
    answer. Our 100-parallel test would see 99 x 409 unless clients retried.

## Decision

- **Option A.** No `locked_at` column: the inserting transaction *is* the lock,
  and Postgres releases it on commit, rollback or crash.
- **Scope:** keys are unique per `(merchant_id, key)`. Two merchants may use
  the same key.
- **Request identity:** `request_hash` = sha256 of method, path and the
  validated body as canonical JSON (sorted keys, no whitespace). Key order and
  spacing don't matter; a different amount, endpoint or method does.
- **What gets stored:**
  - success responses (201/200);
  - *deterministic* errors raised by the business logic (404, 409, 422): a
    retry would get the same answer, so it gets the stored one. The work runs
    in a `SAVEPOINT`, so any rows it wrote before failing are undone while the
    key row is kept.
- **What is not stored:**
  - request validation errors (bad JSON, `amount_paise: 100.0`, missing
    header): rejected before the key is claimed, so the client can fix the
    body and reuse the key;
  - unexpected errors (DB failure, bug): the whole transaction rolls back,
    key included, so a retry runs for real.
- **Replays** return the stored status and body, byte-for-byte (responses are
  serialised as canonical JSON because JSONB does not keep key order), plus
  the header `Idempotent-Replayed: true`.
- **Database backstops** (migration 0004):
  - a deferred trigger rejects a COMMIT that leaves a key without a stored
    response (otherwise retries would look "in progress" forever);
  - a trigger makes a stored response write-once.
- The 2 s `lock_timeout` covers **only the claim**; it is reset right after.
  The payment's row lock has its own limit (`PAYMENT_LOCK_TIMEOUT_MS`, Week 3
  step 9), which fails as a DB error so the key is rolled back, not stored.

## Consequences

**Positive**
- Exactly-once effect per key, enforced by a unique index, not by app logic.
- No stuck keys and no stale-lock tuning: crash = rollback = key released.
- Concurrent retries normally get the real answer (as long as the first
  request finishes within 2 s), not a 409 they must retry.
- Proven by tests against a real server: 100 parallel copies of authorize, and
  of capture, produce one payment / one set of ledger entries and 100
  byte-identical responses (`tests/integration/test_concurrency.py`).

**Negative**
- **A waiting duplicate holds a DB connection** (and a server thread) for up
  to 2 s. A flood of duplicates can use up the pool. Mitigations later: rate
  limiting (Week 3), a shorter wait.
- **Slow requests turn duplicates into 409s.** If the first request takes more
  than 2 s, duplicates get 409 and must retry.
- **Keys are kept forever** for now. A retention job (e.g. delete keys older
  than 24 h) is **planned**; deleting keys is safe, unlike ledger rows.
- An unknown `merchant_id` fails the key row's foreign key and returns 422
  `invalid_reference` (not stored). This goes away when Week 3 takes the
  merchant from the auth token.

## When to revisit

- Requests that can legitimately take longer than a few seconds (e.g. calling
  a real card network): option B, or a job queue, becomes the better fit.
- Connection-pool pressure from waiting duplicates shows up in metrics.
