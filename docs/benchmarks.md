# Benchmarks

Local benchmark of the payments API, Week 4 step 4 (2026-12-20). Every number
here comes from a file in [`raw/`](benchmarks/raw/) (k6 `--summary-export`
JSON, k6's printed summary, `check-invariants` output, Prometheus queries).
No number outside [Live smoke run](#live-smoke-run-deployed-free-tier-2026-12-21)
is from a deployed instance: the free tier's smoke run is reported there,
separately, and is not comparable with the local numbers.

## Summary

- **Sustained capacity: 32 iterations/s ≈ 101 requests/s**, on **one uvicorn
  worker** (one Python process). In the ramp p95 stays at 14–32 ms up to
  28 it/s and reaches 176 ms at 32; at 29 it/s (90%) a 2-minute run had
  p50 12 ms, p95 20 ms, p99 26 ms.
- **Past capacity it falls off a cliff, not a slope.** At 150% (48 it/s
  offered) the API served 105 req/s, but every request queued: p95 5.0 s,
  and k6 dropped 1,518 iterations it could not start. Nothing is rejected
  early: no 503s, so the client only finds out by waiting.
- **The bottleneck is the API's CPU**, not the database: under load the API
  container used ~124% CPU, Postgres ~20%, Redis ~5%. About 10 ms of Python
  CPU per request.
- **The rate limiter holds under load**: 5 merchants offered 150% of their
  summed limit got 1,381 × 429 in 60 s; their 2xx stayed at 51.5/s (the
  50 req/s limit plus the initial bursts) with p95 14 ms.
- **Correctness held in every run**: 0 invariant violations over 60,171
  payments (the whole DB, after every run), 0 × 5xx, 0 × 409, every
  replay byte-identical, and each idempotency storm (20, 100 and 500
  concurrent requests with one key) created **exactly one payment**.
- Getting there took three attempts. The two that failed are kept, with
  their evidence, because both are findings: see [Findings](#findings).

## Setup

| | |
|---|---|
| Machine | 12 CPUs, 7 GiB RAM, Windows laptop, WSL2 (kernel 6.6.87.2), plugged in, sleep off for attempt 3 |
| Software | Docker 29.10.2, Python 3.12.16, PostgreSQL 16.13, Redis 7.4.9, k6 v2.4.0 |
| API | the `make stack` image, **1 uvicorn worker**, `DB_POOL_SIZE=5` (default; up to 15 with overflow), rate limit 10 req/s per merchant, burst 20 |
| Where | everything in local Docker on that one machine; k6 runs in the compose network and calls `http://api:8000` (no WSL2 port forwarding). k6 itself used ~10–15% CPU on the same host. |
| Code | commit `ae80722` + the uncommitted `loadtest/bench.sh` fix that is part of this step's commit (an output-path fix; the API is unchanged). `raw/*-env.txt` records this. |

Why one worker: it is what the free-tier deploy runs, and the Prometheus
metrics are per process (ADR 0006); several workers would need Prometheus
multiprocess mode. So these are **per-process** numbers (decision recorded
in the Week 4 plan).

### The workload

`loadtest/mix.js`, one iteration = one payment's life: authorize, then
capture (70%; 30% of those are then half refunded), void (15%), or nothing
(15%); then one GET. That is 3.06 requests per iteration, plus 5% of writes
replayed with the same `Idempotency-Key` (the replay must be byte-identical):
**~3.16 requests per iteration**. Shares: authorize 32.7%, capture 22.9%,
refund 6.9%, void 4.9%, GET 32.7%.

**How load is offered:** k6 **arrival-rate** executors (an open model):
N iterations start every second whatever the latency, the way real users
arrive. A closed loop (VUs that wait for each answer) offers less load
when the API slows down, which hides overload; and with no think time it
mostly measured 429s (92% in the step 3 smoke run). Iteration *i* uses
merchant *i mod 100*, so the load is spread evenly and each merchant sees
at most ~1.5 req/s, far below its 10 req/s limit: the mix runs measure the
API, not the limiter. The limiter has its own run.

**Capacity rule** (fixed in `loadtest/ramp_table.py` before the runs, so the
number isn't chosen by eye): the highest ramp level where ≥ 95% of the
offered iterations completed with p95 < 500 ms, and every lower level passed
too.

## Results (attempt 3, 19:01–19:10 UTC)

### Capacity ramp, 2-minute holds (18:08–18:17 UTC)

`make bench-ramp` with `STEPS="20 24 28 32" HOLD_S=120`
([table](benchmarks/raw/ramp-01-steps.table.txt)). The VM was not paused
during it (Prometheus has no gaps).

| it/s offered | ≈ req/s | done | p50 | p95 | p99 | rule |
|---:|---:|---:|---:|---:|---:|---|
| 20 | 63 | 100% | 10 ms | 16 ms | 21 ms | pass |
| 24 | 76 | 100% | 10 ms | 14 ms | 19 ms | pass |
| 28 | 88 | 100% | 10 ms | 32 ms | 250 ms | pass |
| 32 | 101 | 100% | 10 ms | 176 ms | 269 ms | pass |

**Capacity: 32 it/s.** The tail is already rising at 28–32 it/s (p99
250–269 ms): the API is close to full. The ramp stopped at 32, so the true
limit is somewhere between 32 it/s and the 35 it/s that failed to hold in
attempt 1.

### Mix at 50 / 90 / 150% of capacity, 2 minutes each

`make bench CAPACITY=32`. Outcomes are counted per response; there were no
4xx other than those shown, and no network errors.

| Run | Offered it/s | Served req/s | p50 | p95 | p99 | 2xx | 409 | 429 | 5xx | Dropped iterations |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 50% | 16 | 51.0 | 12 ms | 18 ms | 435 ms ¹ | 6,124 | 0 | 0 | 0 | 0 |
| 90% | 29 | 91.9 | 12 ms | 20 ms | 26 ms | 11,028 | 0 | 0 | 0 | 0 |
| 150% | 48 | 105.0 | 4.6 s | 5.0 s | 5.2 s | 13,466 | 0 | 0 | 0 | 1,518 |

¹ One 10-second stall at 19:03:10: Prometheus' p99 went from 25 ms to
~700 ms for that one window and straight back
([`raw/prometheus.txt`](benchmarks/raw/prometheus.txt)). The VM was not paused
(no scrape gap). The cause is not identified; the 90% run, at nearly twice
the load, had no such stall.

Per endpoint, p95 / p99 (ms):

| Run | authorize | capture | refund | void | GET | replay |
|---|---|---|---|---|---|---|
| 50% | 18 / 759 | 18 / 437 | 18 / 458 | 18 / 345 | 8 / 300 | 9 / 227 |
| 90% | 20 / 27 | 22 / 30 | 24 / 31 | 21 / 27 | 12 / 16 | 13 / 18 |
| 150% | 5,002 / 5,233 | 5,036 / 5,244 | 5,062 / 5,221 | 4,987 / 5,174 | 4,920 / 5,132 | 4,939 / 5,180 |

Writes cost about twice a GET when the API is not queuing. At 150% every
endpoint waits in the same queue, so they all look the same.

At 150%, k6 reached its 500-VU cap: each queued iteration holds a VU, and
k6 drops iterations it cannot start (`dropped_iterations`) instead of
queuing them too.

### Rate limiter under load

5 fresh merchants (summed limit 50 req/s), offered 24 it/s ≈ 75 req/s
(150% of their limit) for 60 s; well below the API's capacity, so this
measures the limiter, not the API.

| Served req/s | 2xx | 429 | 2xx per s | p50 | p95 | p99 | 5xx |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 74.5 | 3,092 | 1,381 | 51.5 | 10 ms | 14 ms | 16 ms | 0 |

51.5/s matches the configuration: 50/s steady plus each merchant's burst of
20 spread over the run (5 × 20 / 60 s ≈ 1.7/s).

### Idempotency storms

Many concurrent requests with **one** `Idempotency-Key`, released at the
same instant (`storm.js`); then every VU sends the request again. Each storm
customer is new, so its payment count in the DB is the storm's result.

| Storm | Rate limit | Requests | Payments created | Storm p50 / p95 | DB check |
|---|---|---:|---:|---|---|
| 20 VUs | real (burst 20) | 41 | 1 | 130 / 152 ms | 1 payment |
| 100 VUs | **burst raised to 1000** | 201 | 1 | 519 / 717 ms | 1 payment |
| 500 VUs | **burst raised to 1000** | 1,001 | 1 | 2.2 / 3.1 s | 1 payment |

The 100- and 500-VU storms ran on an API restarted with
`RATE_LIMIT_BURST=1000`: with the real burst of 20, everything past 20
requests gets 429 before the idempotency code runs (correct, but then it
tests the limiter, not idempotency). Each storm used a merchant no other run
touched, because an existing bucket only refills at 10 tokens/s.

No request got 409 `idempotency_key_in_progress`: every concurrent request
got the one stored payment back (201, `Idempotent-Replayed: true`). The
500-VU storm's p95 of 3.1 s is mostly queueing: 500 requests arrive at once
at a process that serves ~100 per second.

### Invariants

`python -m ledger.cli check-invariants` ran over the **whole database**
after every run, in one REPEATABLE READ snapshot: every payment's entries sum
to 0, refunds match `refunded_paise`, postings match ADR 0003, status matches
the amounts, the audit log forms one legal chain, and the whole ledger sums
to 0. Final run: **60,171 payments, 0 violations** (it includes all earlier
attempts' payments). k6's checks: 0 failures in every run (e.g. 11,768
checks at 90%), including every replay being byte-identical with
`Idempotent-Replayed: true`.

## Findings

### 1. One worker is CPU-bound at ~100 req/s

First seen in a smoke run (50 it/s offered), with `docker stats` sampled 3
times under load: **api ~124% CPU, db ~20%, redis ~5%**, served ~88 req/s.
Postgres also showed 12 connections "idle in transaction" (holding a
transaction open while their Python thread waits for CPU). One Python
process runs Python code on about one core (the GIL), so ~100 req/s means
roughly **10 ms of Python CPU per request**. Not the API-key check: that is
one SHA-256 and a unique-index lookup (ADR 0004). Where the 10 ms goes is
not profiled yet (future work). This was a smoke-run observation; the
numbers are not in `raw/`.

### 2. 30-second holds overstated capacity (attempt 1, 17:48–18:05 UTC)

[`raw/attempt1-hold30s/`](benchmarks/raw/attempt1-hold30s/). The first ramp
held each level for only 30 s:

| it/s | 10–30 | **35** | 40 | 50 | 60 |
|---|---|---|---|---|---|
| done | 100% | **100%** | 80% | 53% | 47% |
| p95 | 17–28 ms | **27 ms** | 5.3 s | 7.2 s | 5.9 s |

The rule said 35 it/s, and Prometheus shows the API serving 110–112 req/s
at that level. But the 2-minute run at 90% of that (32 it/s, ~101 req/s)
overloaded **within 10 seconds of starting**: served 104 req/s for the first
10 s, then 81–89 req/s, p95 ~1 s by 10 s in and ~9.7 s later; whole run p95
6.0 s, 429 dropped iterations ([`prometheus.txt`](benchmarks/raw/attempt1-hold30s/prometheus.txt)).
Near capacity there is little spare to absorb a burst, so whether a backlog
starts is partly luck, and 30 s is not long enough to see it. With
2-minute holds (attempt 2's ramp) the rule gave 32 it/s, and the 90% run
of attempt 3 (29 it/s) stayed at p95 20 ms. **Lesson: hold each level for
minutes, not seconds, and check the result with a longer fixed-rate run.**

### 3. Throughput under a backlog: lower once, not reproduced

In attempt 1 every overloaded period served **~84–93 req/s**, clearly below
the 110 req/s the same API served just before without a backlog. That looks
like congestion collapse. A plausible mechanism, not proven: the handlers
are sync, so with a backlog all 40 threads of the default thread pool run
at once and compete for the GIL, each request costs more, and the backlog
can never drain. **It did not reproduce:** attempt 3's 150% run served
105 req/s under a backlog, about the ramp's peak (attempt 2's discarded
run: 106). So the collapse is recorded as observed once, cause unknown.

What did reproduce in every overloaded run: **the API never sheds load.**
Each request joins the queue and waits seconds (p95 5.0–6.6 s), long past
when a client would have given up, instead of being refused fast. That is
the case for the concurrency limit under future work.

### 4. Attempt 2's run was invalid: the VM paused (18:17–18:59 UTC)

[`raw/attempt2-run-interrupted/`](benchmarks/raw/attempt2-run-interrupted/).
The 2-minute 50% run took 35 minutes, and one "request" took 1,044 s, though
k6 times requests out after 60 s. Prometheus, which runs in the same WSL2
VM, has **no samples for about 20 minutes** (18:24:00–18:28:30,
18:33:00–18:46:00, 18:50:30–18:52:30): the whole VM was paused, most likely
Windows sleep. The runs after the resume showed no gaps but started right
after it; their 90% run was overloaded (p95 2.1 s) at a rate that attempt 3
handled at p95 20 ms, so all of that run is discarded. Its ramp (which ran
before the pause, with no gaps) is the one used above. **Lesson: turn sleep
off, and check for scrape gaps before trusting a run.**

## Caveats

- One laptop under WSL2, everything (API, Postgres, Redis, k6, Prometheus,
  Grafana) on it, competing for the same CPUs. Absolute numbers will differ
  on other machines; the shape (CPU-bound single process, cliff at
  capacity) is what carries over.
- One run per configuration in attempt 3; run-to-run variance is not
  measured. The ¹ stall and finding 3 show that runs do vary.
- Per process: how throughput scales with more workers or instances is not
  measured here (future work).

## Future work

- **Profile the ~10 ms of Python CPU per request** (e.g. py-spy on the
  running container) before tuning anything.
- **Multiple workers** (with Prometheus multiprocess mode, ADR 0006), and
  measure how far it scales before Postgres or the pool becomes the limit.
- **Limit concurrency** (e.g. `uvicorn --limit-concurrency` or a bounded
  queue) so overload is shed fast with 503s instead of collapsing
  throughput.

## Live smoke run (deployed free tier, 2026-12-21)

A **smoke run, not a benchmark**: does the public deploy work, and what
latency does a client see? One 60-second run, 186 requests, made with **no
merchant key**, so it only reaches what an anonymous caller can and writes
nothing. Raw files: [`raw/live/`](benchmarks/raw/live/).

| | |
|---|---|
| Target | `https://ledger-api-rbvq.onrender.com`: Render Free web service (0.1 CPU, 512 MB, 1 uvicorn worker), Neon Free Postgres and Render Key Value Free, all in Singapore ([ADR 0007](decisions/0007-hosting.md)) |
| When | 2026-12-21 06:24:43 UTC; the service was awake (first request 313 ms) |
| Client | the laptop in [Setup](#setup), over a home internet connection, so every number includes the public internet both ways; k6 v2.4.0 in Docker |
| Script | [`loadtest/live-smoke.js`](../loadtest/live-smoke.js), open model: `/health` at 2 req/s + an auth lookup at 1 req/s, 60 s |

**What was checked (all passed, 187/187 checks, 0 failed requests, 0 dropped iterations):**

- `GET /health` → 200 `{"status":"ok","database":"ok"}` (one `SELECT 1` on Neon), 121 times.
- `GET /metrics` without a token → 401: `METRICS_TOKEN` is enforced in production.
- `POST /v1/payments` with no key → 401 `unauthenticated` with `WWW-Authenticate`;
  with a malformed key → 401 (rejected by shape, before the database).
- `POST /v1/payments` with a fresh, well-formed random key → 401
  `unauthenticated`, 61 times: the key lookup runs on Neon and finds nothing.
  Authentication comes first, so the rate limiter and the write path were never reached.

| Endpoint (count) | min | p50 | p90 | p95 | p99 | max |
|---|---|---|---|---|---|---|
| `GET /health` (121) | 109 ms | 133 ms | 415 ms | 455 ms | 1.43 s | 2.63 s |
| `POST /v1/payments`, unknown key → 401 (61) | 119 ms | 139 ms | 180 ms | 197 ms | 344 ms | 392 ms |

- **~110 ms is the floor** (the fastest request): mostly the network path
  from the client to Singapore and back. The local benchmark's p50 was 12 ms,
  so on this path the network, not the API, dominates a typical request.
- **`/health` has a tail the auth lookup doesn't** (p90 415 ms vs 180 ms;
  max 2.63 s), although both make one Neon query per request. One 60-second
  run can't say why: candidates are the free instance's 0.1 CPU share and
  connection setup to Neon. Not investigated; a longer run with server-side
  timings (`/metrics`, which needs the token) would tell.

**Not covered here** (they need a merchant key): authorize/capture/refund/
void latency, the rate limiter (429s), idempotent replays. The user ran one
live authorize + capture by hand on 2026-12-21. Not measured: cold-start
time (the service was awake) and throughput (a free 0.1-CPU instance is not
something to load-test; Render can suspend a free service for unusual
traffic).

Reproduce (≈185 requests; keep it small):

```bash
BENCH_OUT=$PWD/docs/benchmarks/raw/live docker compose run --rm \
  --user "$(id -u):$(id -g)" -e BASE_URL=https://ledger-api-rbvq.onrender.com \
  k6 run --summary-export=/out/smoke.json live-smoke.js
```

## Reproduce

```bash
make stack                       # API, Postgres, Redis, Prometheus, Grafana
STEPS="20 24 28 32" HOLD_S=120 make bench-ramp   # ~9 min: table + capacity
make bench CAPACITY=32           # ~10 min: mix 50/90/150%, limiter, storms
```

Turn host sleep off first. Each phase seeds new merchants (the dev DB only
grows). `make check-invariants` re-checks the whole DB at any time. To try
the scripts without overwriting `raw/`, set `BENCH_OUT=/some/dir`.

## Raw files

`raw/` (attempt 3 + attempt 2's clean ramp): `ramp-*` (ramp phase),
`run-*` (bench phase), `*-env.txt` (machine, versions, git, settings),
`*.json` (k6 `--summary-export`), `*.txt` (k6's printed summary),
`*.invariants.txt` (`check-invariants`, storm DB counts),
`ramp-01-steps.table.txt`, `prometheus.txt`.
`raw/attempt1-hold30s/` and `raw/attempt2-run-interrupted/`: the same,
for the two earlier attempts, each with its own `prometheus.txt`.
`raw/live/`: the live smoke run (`smoke.json`, `smoke.txt` without k6's
progress lines, `smoke-env.txt`).
