# payment-ledger

> 🚧 **Work in progress (Week 3).** Payments, the state machine, idempotency
> keys and row locking are built and tested against real concurrency.
> Merchants authenticate with API keys (`Authorization: Bearer sk_...`), and
> each merchant is rate limited (Redis token bucket). Requests that wait
> too long for a busy payment get a retryable `409`. See
> [docs/design.md](docs/design.md) §12.

A REST API for merchants to authorise, capture, refund and void card-style
payments, designed so it can never double-charge a customer or lose money,
and proving it with tests. Every money movement is recorded as double-entry
ledger entries that the **database itself** forces to sum to zero; amounts are
integer paise (never floats); balances are derived from the ledger, never
stored; and the ledger is append-only. Built with Python 3.12, FastAPI,
PostgreSQL 16 and SQLAlchemy 2, and tested against real Postgres via
Testcontainers.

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
  then `RATE_LIMIT_REFILL_PER_S` (10) per second. Every `/v1` request counts,
  GETs and replays included. Over the limit: `429` `rate_limited` with
  `Retry-After` (seconds); a 429 never uses up an `Idempotency-Key`. If Redis
  is down, requests are allowed (fail open) and a warning is logged.
  `RATE_LIMIT_ENABLED=false` turns it off. See
  [ADR 0005](docs/decisions/0005-rate-limiting.md).
- Errors always look like `{"error": {"code": "...", "message": "..."}}`. The
  codes are listed in [design.md §7](docs/design.md#7-request-lifecycle-transactions-and-errors).
- Interactive docs: http://localhost:8000/docs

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

- Every route except `/health` refuses a request without a valid key (`401`)
  and is rate limited (`429`): checked by walking the OpenAPI schema.
- A `401`, a `429` and a lock-timeout `409` never use up an `Idempotency-Key`:
  the same key works afterwards.
- With Redis down (refused or hung), requests still succeed, with one
  throttled warning.

## Docs

- [Design](docs/design.md): data model, double-entry, state machine, idempotency, locking, errors, testing
- [Testing demos](docs/testing-demos.md): planted bugs and the tests that caught them
- [ADR 0001](docs/decisions/0001-integer-paise.md): store money as integer paise
- [ADR 0002](docs/decisions/0002-idempotency-keys.md): idempotency keys claimed in the request's own transaction
- [ADR 0003](docs/decisions/0003-ledger-postings.md): ledger postings for authorize, capture, refund and void
- [ADR 0004](docs/decisions/0004-merchant-api-keys.md): merchant API keys, stored as sha256
- [ADR 0005](docs/decisions/0005-rate-limiting.md): per-merchant rate limiting in Redis, failing open

## License

[MIT](LICENSE)
