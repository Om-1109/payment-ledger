# ADR 0005: Per-merchant rate limiting with a Redis token bucket, failing open

- **Status:** Accepted
- **Date:** 2026-12-20

## Context

- One merchant's traffic, whether a retry loop or a bug, can use up the app's
  threads and the Postgres connection pool, and every other merchant
  slows down with it.
- We may run several app servers, so a limit has to be shared between them.
- Correctness doesn't depend on the limiter. Postgres already guarantees no
  double charge (idempotency keys, row locks, triggers). The limiter only
  protects **capacity**.
- Every request is already authenticated (ADR 0004), so we know the merchant
  before any real work starts.

## Decisions and options considered

### 1. Algorithm: token bucket

1. **Fixed window** (N requests per clock minute)
   - Pro: one `INCR` + `EXPIRE`.
   - Con: lets up to 2N through around a window boundary (N at 0:59, N at
     1:00), and clients all retry at the boundary.
2. **Sliding log** (a timestamp per request, sorted set)
   - Pro: exact.
   - Con: memory and work grow with the limit (one entry per request).
3. **Token bucket** (chosen)
   - Pro: two numbers per merchant. Allows a short burst (`RATE_LIMIT_BURST`)
     and a steady rate (`RATE_LIMIT_REFILL_PER_S`), which is how merchant
     servers really behave. The wait until the next token is known exactly,
     so `Retry-After` is honest.
   - Con: needs an atomic read-modify-write, done as a Lua script (step 7).

### 2. Where the state lives: Redis

- **In-process** (a dict per app server): no network hop, but each server
  has its own bucket, so with N servers a merchant gets N times the limit,
  and a restart refills everything.
- **Postgres**: shared, but it adds a write per request to the very resource
  we are protecting.
- **Redis** (chosen): shared, in memory, and a Lua script runs atomically.
  The script uses Redis `TIME`, so servers whose clocks differ slightly still
  agree on refills.

### 3. Whose bucket: per merchant

- **Per API key**: a merchant could create more keys and get more budget,
  and rotating a key would reset its bucket.
- **Per IP**: merchants run behind NAT and load balancers. Many merchants can
  share one IP, and one merchant can use many.
- **Per merchant** (chosen): matches who we are protecting others from.

### 4. Redis down: fail open

- **Fail closed** (answer 429 or 503 when Redis is unreachable): a cache
  outage becomes a **payments outage**, for a component that doesn't protect
  correctness.
- **Fail open** (chosen): the request is allowed and a warning is logged.
  - Cost: during a Redis outage there is **no limit**. A flood reaches
    Postgres; the pool limits and timeouts are what's left. Correctness
    still holds: no double charges, the ledger stays balanced. Capacity
    doesn't.
  - Latency added during an outage: at most ~50 ms per request (50 ms
    connect and command timeout, client retries off; redis-py retries 3
    times by default).
  - Only `redis.RedisError` fails open. Any other exception is our bug and
    still becomes a 500.
- **Throttled warning:** during an outage, every request would log the same
  line, flooding the logs just when someone is reading them. At most one
  warning per 10 s per process, and the next one says how many were
  suppressed ("Redis unavailable, rate limit not applied (TimeoutError);
  1234 similar warnings suppressed since the last one").

### 5. Where it runs: after auth, before validation and the transaction

Order: **auth -> rate limit -> body validation -> write transaction.**

- After auth, because the bucket key is the merchant from the API key.
- Before the handler, so a 429 never claims an idempotency key and is never
  stored as a replayable response. A retry after `Retry-After` runs for real.
- Everything a merchant sends counts: GETs, idempotent replays and invalid
  bodies, because each one costs us a request's work.
- `/health` is not limited (load balancers poll it).

## Consequences

- `429` with `{"error": {"code": "rate_limited", ...}}` and `Retry-After` in
  whole seconds, rounded up from the bucket's exact wait (at least 1), so
  waiting that long is always enough for one request.
- Settings: `RATE_LIMIT_ENABLED` (default true), `RATE_LIMIT_BURST` (20),
  `RATE_LIMIT_REFILL_PER_S` (10), `REDIS_URL`, `REDIS_TIMEOUT_MS` (50). With
  it disabled, the app creates no Redis client and makes no Redis calls. Test
  apps run with it off unless the test is about rate limiting.
- **Known risk:** auth runs first, so a flood of requests with bad keys still
  costs one indexed DB lookup each and is never rate limited. Per-IP limits
  in front of auth: **planned**.
- **Planned:** `RateLimit-*` headers on successful responses, so clients can
  slow down before they hit 429.

## Tests

- `tests/unit/test_rate_limit_warning.py`: the throttle (injected clock, and
  8 threads x 1,000 events give exactly one warning and lose no count), fail
  open for connection, timeout and response errors, other exceptions not
  swallowed.
- `tests/integration/test_rate_limit_api.py` (real Redis and Postgres): the
  burst passes, then 429 + `Retry-After: 1`; replays and invalid bodies take
  a token; a 429 stores no idempotency key, and the same key works after
  `Retry-After`; buckets are per merchant; `/health` and 401s create no
  bucket; every route except `/health` is limited (walks the OpenAPI schema,
  with a bucket that always refuses); fail open against a dead port and a
  hung server (requests succeed, one warning); disabled = no connection to
  Redis at all.
- Shown to work (not committed): failing *closed* (re-raising the Redis
  error) makes the fail-open tests fail with 500s; removing the limit from
  the accounts router makes the route-walking test fail.
