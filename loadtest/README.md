# Load-test kit

k6 scripts, a seed tool and a benchmark runner for the local container
stack. Numbers from these runs are not benchmarks until they are recorded in
[`docs/benchmarks.md`](../docs/benchmarks.md) with the machine, versions and
commands.

```bash
make stack                          # API, Postgres, Redis, Prometheus, Grafana
make seed                           # 100 merchants x 5 customers -> loadtest/keys.json
make k6-mix VUS=10 DURATION=30s     # mixed workload (closed loop)
make k6-mix EXECUTOR=arrival RATE=20 DURATION=1m   # fixed arrival rate
make k6-storm                       # 20 concurrent requests, one Idempotency-Key
make check-invariants               # every payment + the ledger sum (read-only)

# The benchmark (docs/benchmarks.md), in two phases:
make bench-ramp                     # stepped ramp -> per-level table + capacity
make bench CAPACITY=<it/s>          # mix at 50/90/150%, limiter run, storms
```

Watch it live on the Grafana dashboard at http://localhost:3000.

## Files

| File | What it does |
|---|---|
| `seed.py` | Creates merchants, their API keys and customer accounts **directly in the DB** (`DATABASE_URL`), via the app's services. Every run makes new ones. `--merchants`, `--customers`, `--out`. |
| `lib.js` | Loads `keys.json`; VU *i* uses merchant *(i-1) mod N*; counts responses by outcome (`ledger_responses{outcome}`, `ledger_409{code}`); tags latency by endpoint (`name`). |
| `mix.js` | Each iteration is one payment's life (weights below). `EXECUTOR` = `closed` (default), `arrival` or `ramp` (below). Env: `VUS`, `DURATION`, `THINK_MS`, `RATE`, `MAX_VUS`, `STEPS`, `RAMP_S`, `HOLD_S`, `KEYS_FILE`. |
| `storm.js` | `VUS` (default 20) requests with one key, released together. Env: `VUS`, `MERCHANT`, `BURST`, `REFILL_PER_S`, `KEYS_FILE`. |
| `live-smoke.js` | Smoke run against the **live deploy**, no merchant key: `/health`, the 401 paths, an unknown-key lookup; ~185 requests. Env: `BASE_URL` (required), `DURATION`, `HEALTH_RATE`, `AUTH_RATE`. Results: `docs/benchmarks.md`, "Live smoke run". |
| `bench.sh` | The benchmark: `ramp` phase, then `run <capacity>` phase; `check-invariants` after every run; raw output to `docs/benchmarks/raw/` (`BENCH_OUT` for elsewhere). |
| `ramp_table.py` | Ramp summary JSON -> per-level table, and the capacity by a fixed rule (>= 95% of offered iterations done, p95 < 500 ms, every lower level too). |

## mix.js weights

Per iteration: authorize always; then capture 70% (and refund half the
amount for 30% of captures), void 15%, or leave authorized (15%); then one
GET. That is 3.06 requests per iteration when nothing is rate limited:
authorize 32.7%, capture 22.9%, refund 6.9%, void 4.9%, GET 32.7%. 5% of
writes are also replayed with the same key and must come back byte-identical
with `Idempotent-Replayed: true`. `setup()` prints these shares from the
constants in the script.

Accepted: the success status or 429. Anything else (even a 409) fails a
check, because no VU touches another VU's payment; the `checks` threshold
then makes k6 exit non-zero.

**Mind the rate limit.** Each merchant gets 10 requests/s (burst 20). A VU
with `THINK_MS=0` loops as fast as the API answers, so a few VUs on a few
merchants mostly measure the limiter saying 429 (the 2-VU smoke run was 92%
429).

## How load is offered (`EXECUTOR`)

- `closed` (default): `VUS` loop as fast as the API answers. The load depends
  on latency (a slow API is offered less), so it can't say "N requests/s".
- `arrival`: `RATE` iterations/s start whatever the latency (k6
  `constant-arrival-rate`, an open model, like real users arriving). If the
  API can't keep up, k6 counts `dropped_iterations`. Iteration *i* uses
  merchant *i mod N*, so all merchants share the load evenly.
- `ramp`: like `arrival`, stepping through `STEPS` it/s (`RAMP_S` to get to
  each, then `HOLD_S` at it). Every metric is tagged `level`, which
  `ramp_table.py` turns into a table. Hold long enough: in the benchmark,
  30-second holds overstated sustained capacity (`docs/benchmarks.md`).

## storm.js: "exactly one payment"

- `storm_created` counts 201s with `Idempotent-Replayed: false`: threshold `== 1`.
- After the storm every VU resends the request; its first 201 must carry the
  same payment id as that replay.
- `setup()` creates a fresh customer and prints its id, so the database can
  confirm it: `select count(*) from payments where customer_id = '<id>'` = 1.
- The default of 20 VUs equals the rate-limit burst, so every request reaches
  the idempotency code. More VUs get 429 before it (still correct, but not a
  test of idempotency). The benchmark's 100- and 500-VU storms restart the
  API with `RATE_LIMIT_BURST=1000` and pass `BURST=1000`, on merchants no
  other run touched: an existing bucket only refills at 10 tokens/s, so it
  would not start with 1000 tokens.

## Why k6 runs in Docker

The `k6` compose service (profile `loadtest`, `grafana/k6` pinned) runs on the
compose network and calls `http://api:8000` directly, skipping WSL2's host
port forwarding, which can skew latency. `make k6-*` runs it as your uid
because `keys.json` is mode 0600.

## keys.json risks

`keys.json` (and the benchmark's `storm-keys.json` and `limit-keys.json`)
hold **plaintext API keys** for whatever database `DATABASE_URL` points
at. All three are gitignored, mode 0600, excluded from the Docker build
context, and replaced on every seed. Never seed a shared or deployed database.
Seeded merchants stay forever (append-only ledger); that's fine on a dev DB.
