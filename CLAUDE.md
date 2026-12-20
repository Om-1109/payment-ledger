# CLAUDE.md: payment-ledger

A payments API that must never double-charge or lose money, and proves it with
tests. Portfolio + learning project for a 3rd-year CS student: **explain
decisions as you go**. Design: `docs/design.md`; decisions: `docs/decisions/`.

## How to work in this repo
- Start with a numbered plan and **wait for approval** before writing code.
- Do **one step at a time**. After each step:
  (a) 3–5 bullets on what you did and why,
  (b) a command to verify it,
  (c) a Conventional Commit message (e.g. `feat(db): ...`),
  (d) stop and wait for "next".
- If something fails, explain the **root cause** before fixing it.
- When asked "why", answer at interview level: short, concrete, with the trade-off.
- **Never `git push`**, and never run anything destructive (`docker compose down -v`,
  dropping data, force operations) without asking. The user commits and pushes.
- Docs claim only what the code guarantees **today**; mark the rest "planned".

## Stack (do not swap)
Python 3.12 · FastAPI · Pydantic v2 · PostgreSQL 16 (Docker Compose) ·
SQLAlchemy 2.1 (typed `Mapped[...]`, sync, psycopg 3) · Alembic · uv · ruff ·
mypy --strict · pytest · Testcontainers · Hypothesis · GitHub Actions.
Redis 7 (redis-py, sync) for rate limiting. Later weeks only: k6, Prometheus/Grafana, deploy.

## Non-negotiable rules
- **Money is integer paise**: `BIGINT` columns named `*_paise`, `int` in Python,
  integer in JSON. Never floats. Convert DB `NUMERIC`/`Decimal` results with
  `ledger.services.balance.to_paise`. Amount inputs must use strict ints (reject `100.0`).
- **Double-entry**: entries for each `payment_id` sum to 0. Enforced by the
  deferred constraint trigger in migration `0002` (SQLSTATE `23514` at COMMIT).
- **Ledger is append-only**: no UPDATE/DELETE/TRUNCATE (trigger, SQLSTATE `23001`).
  Fix mistakes with reversing entries.
- **Balances are derived** (`SUM` of entries), never stored. Exception:
  `payments.refunded_paise`, written only by the refund service in the same
  transaction as the refund entries.
- **Postings** (ADR 0003): authorize/void post nothing; capture = customer -A,
  merchant +A; refund = merchant -R, customer +R. Always via `_post()` (both legs).
- **Status changes only via `services/state_machine.transition()`**, plus an
  `audit_log` row in the same transaction. `audit_log` is append-only too.
- **Every write endpoint** requires `Idempotency-Key` and runs through
  `run_idempotent()` inside the handler's `with session.begin():` (use the
  `_run()` helper in `api/payments.py`). Services never begin/commit.
- **Locking:** mutate a payment only after `_lock_payment()` (`SELECT ... FOR
  UPDATE`, scoped to the merchant, waiting at most `lock_timeout_ms` =
  `settings.payment_lock_timeout_ms`). Lock order: idempotency key -> payment ->
  accounts by ascending id. Don't lock accounts unless a rule needs it.
  Bound lock waits with `services/locking.local_lock_timeout()`, and never catch
  its `55P03` as a `DomainError` (it would be stored on the key; D6).
- **Errors:** services raise `DomainError` subclasses (`NotFound`/`Conflict`/
  `Unprocessable`) with a stable `code`; never `HTTPException`. The HTTP mapping
  and DB SQLSTATE mapping live in `api/errors.py`. One shape:
  `{"error": {"code", "message"}}`.
- **One write transaction per request**, committed inside the handler/service via
  `with session.begin():` *before* the response is built. Never commit in a
  dependency's teardown: a 2xx must never be sent for something that failed to commit.
  The only other transaction is the auth lookup (`api/auth.py`): read-only, and
  committed before the write transaction starts.
- **Auth + rate limit:** every `/v1` router has
  `dependencies=[REQUIRE_MERCHANT, RATE_LIMIT]` (ADR 0005); handlers that
  need the caller take `MerchantDep`. The merchant comes from the API key, never
  from the request. Audit `actor` = `merchant.actor` (`api_key:<key_id>`).
- **No secrets in the repo**: config comes from env / `.env` (gitignored);
  keep `.env.example` up to date when adding settings.
- Type hints everywhere; `ruff` and `mypy --strict` must pass (incl. `tests/`, `alembic/`).
- **Every feature ships with tests.** Integration tests use real Postgres via
  Testcontainers: never SQLite, never DB mocks.

## Layout
- `src/ledger/api/`: routers + Pydantic schemas (`extra="forbid"` on inputs). HTTP only.
  `errors.py` = error handlers + `classify_db_error`.
- `src/ledger/services/`: business logic; takes a `Session`, knows nothing about HTTP.
  `state_machine.py` (pure), `payments.py`, `idempotency.py`, `errors.py`.
- `src/ledger/models/`: SQLAlchemy models; import new models in `models/__init__.py`.
- `src/ledger/db/session.py`: engine, session factory, `get_session` dependency.
- `src/ledger/main.py`: `create_app(settings)` factory (run with `--factory`).
- `src/ledger/ratelimit.py`: Redis token bucket (one Lua script, Redis `TIME`) and
  `make_redis()`. `api/ratelimit.py`: the per-merchant dependency, fail open on
  `redis.RedisError` with a throttled warning.
- `loadtest/`: `seed.py` (merchants + keys -> gitignored `keys.json`, never
  shipped in the image) and k6 scripts run via the `k6` compose service.
- `observability/`: Prometheus config + provisioned Grafana datasource/dashboard
  (`tests/unit/test_observability.py` checks the dashboard's metric names).
- `alembic/versions/`: hand-written migrations, ids `0001`, `0002`, ... (`--rev-id`).
- `tests/unit/` (no DB), `tests/integration/` (auto-marked `integration`).

## Commands
```
make setup | up | down | migrate | run | image | stack   # stack = API+Prom+Grafana in Docker
make seed | k6-mix | k6-storm                            # load tests against `make stack`
make test | test-unit | lint | fmt | typecheck | check   # check = what CI runs
uv run alembic revision --rev-id 0005 -m "..."           # then write it by hand
uv run alembic check                                     # models vs DB drift must be empty
```

## Conventions and gotchas
- Enum-like columns: `VARCHAR` + CHECK (`Enum(..., native_enum=False,
  create_constraint=True)`), not native Postgres ENUMs.
- Constraint names come from the naming convention in `models/base.py`; use
  `op.f(...)` in migrations.
- IDs: UUID with `server_default=gen_random_uuid()`; timestamps `TIMESTAMPTZ` `now()`.
- `ledger_entries.payment_id` has an FK to `payments` (0003), and `kind` is
  NOT NULL. Tests that insert entries directly must create a payment first:
  `insert_payment()` + `post_entries(..., kind=...)` in `tests/integration/conftest.py`.
- Migrations are forward-only in practice: never rely on `downgrade()` for
  real data (ADR 0003). Check a new migration with a downgrade/upgrade round
  trip on the dev DB and `alembic check` (also run as a test).
- Amount fields use `AmountPaise` (strict int, `> 0`, `<= BIGINT max`) from
  `api/schemas.py`.
- Idempotent responses are canonical JSON (sorted keys) so replays are
  byte-identical; tests compare `resp.content`.
- To hold a row lock in a test, use `tests/integration/row_lock.row_locked()`
  (its own thread, lets go after 10 s): a missing timeout then fails the test
  instead of hanging it.
- Concurrency tests (`test_concurrency.py`) run a real uvicorn in a thread +
  `threading.Barrier`; `TestClient` is not real concurrency. When adding a lock,
  prove the test fails without it.
- Test isolation = **fresh UUIDs per test**, not rollback (the deferred trigger
  only fires on real COMMIT; the ledger can't be deleted from).
- pytest runs with `filterwarnings = error`: fix deprecations, don't silence them.
  (Example: `TestClient` needs `httpx2`, not `httpx`.)
- Testcontainers imports: `testcontainers.community.postgres`, `testcontainers.community.redis`.
- Test apps run with `rate_limit_enabled=False` (the `client` fixture,
  `live_server.serve()`), so tests never need a Redis at localhost:6379. Only
  rate-limit tests turn it on, against Testcontainers Redis.
- Build Redis clients with `make_redis()`: 50 ms timeouts and **retries off**
  (redis-py 6+ retries 3x with backoff by default, which multiplies outage latency).
- Timing tests against Redis take their bounds from Redis `TIME` read around the
  calls, never from sleep lengths, so slow runners can't make them flaky.
- CI uses `uv sync --locked`: commit `uv.lock` with any dependency change.
