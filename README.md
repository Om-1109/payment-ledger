# payment-ledger

**[Try it in your browser](https://ledger-api-rbvq.onrender.com/playground)**: a
guided demo with big buttons. Create a customer, take a payment, refund part
of it, see the ledger, then try to break it. Nothing to install, no key to type.

<!-- DEMO GIF: record the playground (about 20 s), save it as docs/demo.gif,
     then replace this comment with:
     ![The playground: authorize, capture, refund, ledger](docs/demo.gif) -->

A REST API for merchants to authorise, capture, refund and void card-style
payments, designed so it can never double-charge a customer or lose money,
and proving it with tests. Every money movement is recorded as double-entry
ledger entries that the **database itself** forces to sum to zero; amounts are
integer paise (never floats); balances are derived from the ledger, never
stored; and the ledger is append-only. Built with Python 3.12, FastAPI,
PostgreSQL 16 and SQLAlchemy 2, and tested against real Postgres via
Testcontainers (625 tests; CI runs ruff, mypy --strict and all of them).

**Live demo:** https://ledger-api-rbvq.onrender.com (free tier, Singapore).
The bare URL opens the [playground](https://ledger-api-rbvq.onrender.com/playground);
the interactive API docs, with a "Start here" guide and pre-filled examples,
are at [`/docs`](https://ledger-api-rbvq.onrender.com/docs). No real money:
amounts are test paise.

## Try the live demo

Three ways, from least to most typing:

1. **In the browser:** [`/playground`](https://ledger-api-rbvq.onrender.com/playground).
   One full run, "try to break it" included, is 9 requests.
2. **From a terminal:** [`scripts/demo.sh`](scripts/demo.sh) runs the same
   flow and checks every answer (exit status 0 only if all were as expected).
   It needs bash and curl, and uses jq if you have it.
   ```bash
   BASE_URL=https://ledger-api-rbvq.onrender.com DEMO_KEY=<the key below> scripts/demo.sh
   ```
   On a `429` it waits `Retry-After`; if a request gets no answer (a dropped
   connection) it retries a few times. Both retries reuse the **same**
   `Idempotency-Key`, so a retry can never charge or refund twice.
3. **By hand with `curl`:** below.

One demo merchant with a **published key**, so you can try it with `curl`
right away. Its rate limit is strict on purpose: **10 requests, then one
every 10 s** (the walkthrough below uses 5; `/health` isn't limited). The free instance sleeps when
idle: the **first request can take about a minute**.

```bash
BASE=https://ledger-api-rbvq.onrender.com
AUTH="Authorization: Bearer sk_6QVQcqTvMPXiDHaq0LsA6tpwYF33Kh_mg2KtWPWrCIE"
M=2d677b7e-4782-4686-83f4-2bb8d8287f2a
id()  { python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])'; }
key() { python3 -c 'import uuid; print(uuid.uuid4())'; }   # a fresh Idempotency-Key

curl -s -w '\n' $BASE/health               # may take ~1 min if the service was asleep
C=$(curl -s -X POST $BASE/v1/accounts -H "$AUTH" -H 'content-type: application/json' -d '{}' | id)

# Authorize Rs 500.00, capture it, refund Rs 200.00
P=$(curl -s -X POST $BASE/v1/payments -H "$AUTH" -H 'content-type: application/json' \
  -H "Idempotency-Key: $(key)" -d "{\"customer_id\":\"$C\",\"amount_paise\":50000}" | id)
curl -s -w '\n' -X POST $BASE/v1/payments/$P/capture -H "$AUTH" -H "Idempotency-Key: $(key)"
curl -s -w '\n' -X POST $BASE/v1/payments/$P/refund -H "$AUTH" -H 'content-type: application/json' \
  -H "Idempotency-Key: $(key)" -d '{"amount_paise":20000}'

curl -s $BASE/v1/payments/$P -H "$AUTH" | python3 -m json.tool   # the payment + its 4 ledger entries
```

- **Use a fresh UUID as `Idempotency-Key`** (`$(key)` above). Every visitor
  shares the demo merchant, so a key like `test` may already be taken by
  someone else: you'd get their stored response, or a `422`.
- A `429` means the shared bucket is empty: wait the `Retry-After` seconds.
  Someone else may be using it.
- Anyone with the key can act on a demo payment **whose id they know**
  (there is no list endpoint). The merchant balance
  (`GET $BASE/v1/accounts/$M/balance`) is every visitor's total.
- Why the demo is built this way, and its risks: [ADR 0008](docs/decisions/0008-public-demo.md).

## Architecture

```mermaid
flowchart LR
    client([Client]) -->|HTTPS| api
    subgraph render["Render Free, Singapore"]
        api["FastAPI, 1 uvicorn worker<br/>auth → rate limit → handler<br/>one write transaction per request"]
        kv[("Key Value (Redis protocol)<br/>token bucket per merchant")]
    end
    subgraph neon["Neon Free, Singapore"]
        pg[("PostgreSQL 16<br/>double-entry ledger + triggers<br/>payments, idempotency keys, audit log")]
    end
    api -->|"TLS verify-full<br/>key + merchant's limit in 1 query,<br/>then the write transaction"| pg
    api -->|"one Lua script per request<br/>(fail open if down)"| kv
```

- Postgres is the source of truth: the ledger's sum-to-zero rule and
  append-only rule are triggers, so no code path can break them.
- Redis/Key Value only protects capacity. If it's down, requests are allowed
  (fail open); correctness never depends on it.
- Locally, `make stack` adds Prometheus and Grafana (not deployed). Deploy,
  rollback and incident steps: [runbook](docs/runbook.md).

## Measured numbers

Every number has a raw file behind it in [docs/benchmarks.md](docs/benchmarks.md).

| What | Result | Where |
|---|---|---|
| Sustained capacity, one process | **~101 requests/s** (32 payment lives/s) | local, 12-CPU laptop (WSL2), k6 |
| Latency at 90% of capacity | p50 **12 ms**, p95 **20 ms**, p99 **26 ms** | local |
| Past capacity | queues, no early rejection: p95 5.0 s at 150% | local |
| Correctness under load | **0** invariant violations over 60,171 payments; 0 × 5xx | local |
| Idempotency storms (20, 100, 500 concurrent requests, one key) | **exactly 1 payment** each | local |
| Live `/health` from the author's laptop (India → Singapore) | p50 **133 ms**, p95 455 ms (one 60 s run) | live, 2026-12-21 |
| Demo rate limit | 10 × `200`, then `429` | live, checked 2026-12-21 |

The local and live numbers are not comparable: the live ones are mostly
network time (a ~110 ms floor), on a free 0.1-CPU instance.

## Run locally

Prerequisites: [uv](https://docs.astral.sh/uv/), Docker (with Compose) and `make`.

```bash
make setup     # create .env from .env.example, install dependencies
make up        # start Postgres 16 and Redis 7, wait until both are healthy
make migrate   # create the tables and ledger triggers
make run       # API on http://localhost:8000 (interactive docs at /docs)
```

Create a merchant and its API key (admin CLI; the key is shown **once**):

```bash
uv run python -m ledger.cli create-merchant
# merchant_id: 3f2b...
# key_id:      9c1d...
# api_key:     sk_...      <- store it now; only its sha256 is kept
uv run python -m ledger.cli create-key --merchant-id <merchant_id>   # another key (rotation)
uv run python -m ledger.cli revoke-key --key-id <key_id>             # takes effect immediately
uv run python -m ledger.cli set-rate-limit --merchant-id <merchant_id> --burst 10 --refill-per-min 6
uv run python -m ledger.cli clear-rate-limit --merchant-id <merchant_id>   # back to the default
```

Try it:

```bash
curl -s localhost:8000/health
id() { python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])'; }  # read "id" from JSON

M=<merchant_id>; KEY=<api_key>      # from create-merchant above
AUTH="Authorization: Bearer $KEY"
C=$(curl -s -X POST localhost:8000/v1/accounts -H "$AUTH" -H 'content-type: application/json' -d '{}' | id)

# Authorize Rs 500.00. Run it twice: same key -> same payment, header Idempotent-Replayed: true
P=$(curl -s -X POST localhost:8000/v1/payments -H "$AUTH" -H 'content-type: application/json' \
  -H 'Idempotency-Key: order-1' -d "{\"customer_id\":\"$C\",\"amount_paise\":50000}" | id)

curl -s -X POST localhost:8000/v1/payments/$P/capture -H "$AUTH" -H 'Idempotency-Key: order-1-capture'
curl -s -X POST localhost:8000/v1/payments/$P/refund -H "$AUTH" -H 'content-type: application/json' \
  -H 'Idempotency-Key: order-1-refund-1' -d '{"amount_paise":20000}'

curl -s localhost:8000/v1/payments/$P -H "$AUTH" | python3 -m json.tool  # payment + entries
curl -s localhost:8000/v1/accounts/$M/balance -H "$AUTH"  # 30000: got Rs 500, refunded Rs 200
```

Or run the whole flow and its checks: `BASE_URL=http://localhost:8000 DEMO_KEY=$KEY scripts/demo.sh`.
For the playground at http://localhost:8000/playground, put a key in `.env` as
`DEMO_API_KEY=...` and restart `make run` (without one, the page says "demo
not configured").

## Run the full stack in containers

The same image runs locally and on the deploy (`Dockerfile`: multi-stage uv
build, non-root user, health check on `/health`).

```bash
make stack     # db, redis, migrations, API, Prometheus, Grafana (all on 127.0.0.1)
docker compose exec api python -m ledger.cli create-merchant   # a key for the container API
make down      # stop everything; data stays in the volumes
```

- API: http://localhost:8000 (same port as `make run`: use one or the other, or set `API_PORT`)
- Prometheus: http://localhost:9090 (scrapes `/metrics` every 5 s)
- Grafana: http://localhost:3000, dashboard "payment-ledger: API overview"
  (requests/s, p50/p95/p99, 5xx share, 429s, 409s by code, rate-limit
  fail-open, DB pool). Anonymous users can view; `admin` / `GRAFANA_ADMIN_PASSWORD` to edit.

`make up` still starts only Postgres and Redis (compose profiles `app` and `obs`).

Load tests (k6 in Docker against this stack): see [`loadtest/README.md`](loadtest/README.md).

## Run the tests

```bash
make test        # all tests; integration tests start their own Postgres container (needs Docker)
make test-unit   # unit tests only, no Docker
make check       # what CI runs: ruff, mypy --strict, all tests
# deep property-test run (~10,000 operations each; see design.md §11):
HYPOTHESIS_PROFILE=thorough uv run pytest -s tests/integration/test_payments_stateful.py tests/integration/test_payments_concurrent_property.py
```

Run `make` with no arguments to list every target.

## Endpoints

| Method | Path | What it does |
| --- | --- | --- |
| `GET` | `/` | Redirects (`307`) to `/playground` |
| `GET` | `/playground` | The guided browser demo (HTML; uses `DEMO_API_KEY`) |
| `GET` | `/health` | `200` if the database is reachable, else `503` |
| `POST` | `/v1/accounts` | Create a customer account (INR only) |
| `GET` | `/v1/accounts/{id}/balance` | Your own merchant balance in paise, computed from ledger entries |
| `POST` | `/v1/payments` | Authorize a payment (`201`); no money moves yet |
| `POST` | `/v1/payments/{id}/capture` | Capture the full amount: customer → merchant |
| `POST` | `/v1/payments/{id}/refund` | Refund `amount_paise`, or everything left if omitted |
| `POST` | `/v1/payments/{id}/void` | Cancel an authorization before capture |
| `GET` | `/v1/payments/{id}` | The payment and its ledger entries |

- Every `/v1` endpoint requires **`Authorization: Bearer <api key>`**. The
  merchant is whoever owns the key; sending `merchant_id` in a body is `422`.
  A missing or wrong key is `401` with `WWW-Authenticate: Bearer`. Another
  merchant's payment is `404`. Customer balances can't be read through the API.
- Every `POST /v1/payments…` requires an **`Idempotency-Key`** header. Retrying
  with the same key returns the stored response (`Idempotent-Replayed: true`)
  and does nothing again; the same key with a different body is `422`.
- Amounts are integer paise; `100.0` is rejected.
- If another request holds the same payment for longer than
  `PAYMENT_LOCK_TIMEOUT_MS` (2 s), capture/refund/void answer `409`
  `concurrency_conflict` with `Retry-After: 1`. Nothing was done and the
  `Idempotency-Key` is not used up: retry with the same key.
- **Rate limit** per merchant: a burst of `RATE_LIMIT_BURST` (20) requests,
  then `RATE_LIMIT_REFILL_PER_S` (10) per second, unless the merchant has
  its own limit (`set-rate-limit`: burst and refill per minute, looser or
  stricter; the demo merchant has 10 and 6/min). Every `/v1` request counts,
  GETs and replays included. Over the limit: `429` `rate_limited` with
  `Retry-After` (seconds); a 429 never uses up an `Idempotency-Key`. If Redis
  is down, requests are allowed (fail open) and a warning is logged.
  `RATE_LIMIT_ENABLED=false` turns it off. See
  [ADR 0005](docs/decisions/0005-rate-limiting.md).
- Errors always look like `{"error": {"code": "...", "message": "..."}}`. The
  codes are listed in [design.md §7](docs/design.md#7-request-lifecycle-transactions-and-errors).
- Interactive docs: http://localhost:8000/docs (live: https://ledger-api-rbvq.onrender.com/docs).
  `/`, `/playground`, `/health` and the docs need no key and aren't rate limited.

## What the tests prove

Against a real server and a real Postgres (`tests/integration/test_concurrency.py`):

- 100 parallel authorizes with one `Idempotency-Key` → exactly 1 payment and
  100 byte-identical responses. The same for capture → exactly one set of
  ledger entries.
- 100 parallel captures with different keys → exactly 1 succeeds.
- 100 parallel partial refunds → never more than the captured amount.
- An unbalanced ledger write fails at COMMIT and the client gets an error,
  never a `2xx`.

Property tests ([Hypothesis](https://hypothesis.readthedocs.io/), real API, real Postgres):

- **Stateful:** random sequences of payment operations, including ones that
  must fail, checked against a small model after every request; ledger
  invariants (entries sum to zero, refunds match the ledger, postings,
  status, audit chain) checked after every step.
- **Concurrent:** random batches of 20–100 operations fired at once at a live
  server; whatever the interleaving, every reply is an allowed outcome and
  the invariants hold.
- Two planted bugs (a wrong refund amount, the row lock removed) are caught:
  [docs/testing-demos.md](docs/testing-demos.md).

Auth, rate limit and lock timeout:

- Every `/v1` route refuses a request without a valid key (`401`) and is
  rate limited (`429`): checked by walking the OpenAPI schema. The public
  routes (`/`, `/health`, `/docs`, `/openapi.json`, `/redoc`) need no key
  and aren't limited; `/metrics` needs `METRICS_TOKEN` in production.
- A `401`, a `429` and a lock-timeout `409` never use up an `Idempotency-Key`:
  the same key works afterwards.
- With Redis down (refused or hung), requests still succeed, with one
  throttled warning.
- A merchant's own limit replaces the default for that merchant only, from
  its next request; the bucket's refill is exact at per-minute rates
  (tested against Redis 7 and Valkey 8, with bounds from Redis `TIME`).

Deploy:

- `verify-full` TLS to Postgres connects with the right CA file and refuses
  a wrong CA or host name (`tests/integration/test_postgres_tls.py`).
- The start scripts migrate before serving, and a failed migration never
  starts the server (`tests/unit/test_start_scripts.py`).

## Docs

- [Design](docs/design.md): data model, double-entry, state machine, idempotency, locking, errors, testing
- [Testing demos](docs/testing-demos.md): planted bugs and the tests that caught them
- [ADR 0001](docs/decisions/0001-integer-paise.md): store money as integer paise
- [ADR 0002](docs/decisions/0002-idempotency-keys.md): idempotency keys claimed in the request's own transaction
- [ADR 0003](docs/decisions/0003-ledger-postings.md): ledger postings for authorize, capture, refund and void
- [ADR 0004](docs/decisions/0004-merchant-api-keys.md): merchant API keys, stored as sha256
- [ADR 0005](docs/decisions/0005-rate-limiting.md): per-merchant rate limiting in Redis, failing open
- [ADR 0006](docs/decisions/0006-prometheus-metrics.md): Prometheus metrics with our own middleware; `/metrics` outside auth and the rate limit
- [ADR 0007](docs/decisions/0007-hosting.md): hosting at $0: Render Free + Neon Free, in Singapore
- [ADR 0008](docs/decisions/0008-public-demo.md): a public demo key with its own strict rate limit, and the playground that uses it
- [Benchmarks](docs/benchmarks.md): local load test and the live smoke run, with raw files
- [Runbook](docs/runbook.md): deploy, roll back, rotate secrets, the demo merchant, when things break
- Release notes: [1.1.0](docs/releases/v1.1.0.md) (the playground), [1.0.0](docs/releases/v1.0.0.md)

## License

[MIT](LICENSE)
