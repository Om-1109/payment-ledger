# ADR 0006: Prometheus metrics with our own middleware; /metrics outside auth and the rate limit

- **Status:** Accepted
- **Date:** 2026-12-20

## Context

- Week 4 adds load tests and a public deploy. We need request rates,
  latency percentiles and error rates per endpoint, plus numbers no status
  code shows: how often Redis failed open (ADR 0005), and how busy the DB
  connection pool is.
- Prometheus pulls: it scrapes an HTTP endpoint every few seconds.
- The scraper is not a merchant. It has no API key and no bucket.

## Decisions and options considered

### 1. Library: plain `prometheus-client` + a small ASGI middleware

1. **`prometheus-fastapi-instrumentator`**
   - Pro: a few lines to wire up.
   - Con: another dependency with its own label and bucket defaults; we still
     need our own code for error codes, fail-open and the pool.
2. **Plain `prometheus-client`** (chosen)
   - Pro: one small, official library. We choose every label and bucket, and
     the middleware is about 40 lines we can test.
   - Con: we maintain the middleware.

### 2. Labels: route template, method, status; error `code` on a separate counter

- `route` is the template (`/v1/payments/{payment_id}`), never the raw path.
  Raw paths would create one time series per payment (unbounded memory, in
  the app and in Prometheus) and publish ids. Unmatched paths share one
  label, `<unmatched>`, so a scanner can't create series either.
- `ledger_error_responses_total{status,code}`: a 409 can be a lock timeout
  (`concurrency_conflict`, retry) or an `invalid_transition` (don't). Only
  the code tells them apart. Stored errors replayed from an idempotency key
  are counted too: they are responses the client received.
- `/metrics` itself is not counted, so requests/s is API traffic only.

### 3. Pool numbers are read at scrape time

- A custom collector reads `engine.pool` when Prometheus scrapes. A gauge
  set during requests would freeze at its last value when traffic stops.

### 4. `/metrics`: no merchant auth, never rate limited, optional token

- Not rate limited: it has no merchant, and throttling the scraper would
  blind us exactly during a traffic spike.
- **Is open `/metrics` safe?** It exposes traffic volume, latency and error
  rates per endpoint. No money, no ids, no customer data (tested: no ids in
  the output). On localhost that is fine. On the internet it tells an
  attacker when we are struggling and which endpoints are slow, and every
  scrape costs a little CPU. So:
  - `METRICS_TOKEN` unset (local): open.
  - `METRICS_TOKEN` set (public deploy, D1): `Authorization: Bearer <token>`,
    compared in constant time, or `401`. A merchant API key does not open it.
  - An empty value counts as unset, and a set token must be at least 16
    characters.

### 5. One registry per app, one process

- Each `create_app()` gets its own `CollectorRegistry`: tests build many
  apps in one process, and the global registry refuses duplicate names.
- Metrics live in process memory. With several uvicorn workers, each scrape
  would hit one random worker. The deploy runs one worker. Multi-worker local
  benchmarks are settled in Week 4 step 4.

## Consequences

- Error handlers and `_canonical_response` must call `record_error_code`;
  an error response without one is counted as `code="unknown"`, which the
  dashboard can show as a bug.
- Histogram buckets (5 ms to 10 s) bound percentile precision: Prometheus
  interpolates p95/p99 inside a bucket.
