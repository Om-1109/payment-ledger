# Load-test kit

k6 scripts plus a seed tool for the local container stack. Numbers from these
runs are not benchmarks until they are recorded in `docs/benchmarks.md`
(Week 4 step 4) with the machine, versions and commands.

```bash
make stack                          # API, Postgres, Redis, Prometheus, Grafana
make seed                           # 100 merchants x 5 customers -> loadtest/keys.json
make k6-mix VUS=10 DURATION=30s     # mixed workload
make k6-storm                       # 20 concurrent requests, one Idempotency-Key
```

Watch it live on the Grafana dashboard at http://localhost:3000.

## Files

| File | What it does |
|---|---|
| `seed.py` | Creates merchants, their API keys and customer accounts **directly in the DB** (`DATABASE_URL`), via the app's services. Every run makes new ones. `--merchants`, `--customers`, `--out`. |
| `lib.js` | Loads `keys.json`; VU *i* uses merchant *(i-1) mod N*; counts responses by outcome (`ledger_responses{outcome}`, `ledger_409{code}`); tags latency by endpoint (`name`). |
| `mix.js` | Each iteration is one payment's life (weights below). Env: `VUS`, `DURATION`, `THINK_MS`. |
| `storm.js` | `VUS` (default 20) requests with one key, released together. Env: `VUS`, `MERCHANT`. |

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
429). Step 4 chooses how load is offered (think time or k6's
arrival-rate executors) and states it.

## storm.js: "exactly one payment"

- `storm_created` counts 201s with `Idempotent-Replayed: false`: threshold `== 1`.
- After the storm every VU resends the request; its first 201 must carry the
  same payment id as that replay.
- `setup()` creates a fresh customer and prints its id, so the database can
  confirm it: `select count(*) from payments where customer_id = '<id>'` = 1.
- The default of 20 VUs equals the rate-limit burst, so every request reaches
  the idempotency code. More VUs get 429 before it (still correct, but not a
  test of idempotency); bigger storms are step 4.

## Why k6 runs in Docker

The `k6` compose service (profile `loadtest`, `grafana/k6` pinned) runs on the
compose network and calls `http://api:8000` directly, skipping WSL2's host
port forwarding, which can skew latency. `make k6-*` runs it as your uid
because `keys.json` is mode 0600.

## keys.json risks

It holds **plaintext API keys** for whatever database `DATABASE_URL` points
at. It is gitignored, mode 0600, excluded from the Docker build context, and
replaced on every seed. Never seed a shared or deployed database with it.
Seeded merchants stay forever (append-only ledger); that's fine on a dev DB.
