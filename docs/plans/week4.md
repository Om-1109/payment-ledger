# Week 4 plan: metrics, load test, deploy, public demo, v1.0.0

- **Status:** step 5 done: live at https://ledger-api-rbvq.onrender.com
  since 2026-12-21 (ADR 0007; runbook; first-deploy fixes `bin/migrate-and-serve`
  and `sslrootcert=<CA file>`; keyless live smoke run in `docs/benchmarks.md`).
  Step 6 in progress: 6.1–6.4 committed (migration 0006 `merchant_rate_limits`,
  bucket in tokens per minute with per-call limits, override read with the key,
  `set-rate-limit` / `clear-rate-limit`). 6.5 = ADR 0008 + runbook "Demo
  merchant". Next: the user creates the demo merchant on Neon and checks its
  limit (runbook, Demo merchant 1–3), then step 7 (README, publishing the key).
- **Updated:** 2026-12-21
- **How we work** (CLAUDE.md): one step at a time. After each step: 3–5 bullets
  on what and why, a command to verify, a Conventional Commit message, then
  stop and wait for "next".
- **Not this project** (future work only): webhooks, multi-currency,
  reconciliation job.

## Approved decisions

- **D1 /metrics: unauthenticated locally, `METRICS_TOKEN` on the public
  deploy.** Never rate limited (a scraper must not be throttled by a
  merchant's bucket, and it has no merchant). Labels use route templates
  (`/v1/payments/{payment_id}`), never raw paths, so no ids leak and the
  number of series is bounded; unmatched paths share one label. If
  `METRICS_TOKEN` is set, `/metrics` needs `Authorization: Bearer <token>`;
  if unset, it is open. Open metrics leak traffic volume and error rates, not
  money or customer data, which is fine on localhost but not on the internet.
- **D2 Plain `prometheus-client`** + our own small ASGI middleware (not
  `prometheus-fastapi-instrumentator`): one small dependency, and we pick the
  labels and buckets. One registry per app (tests build many apps). Metrics
  live in process memory: the deploy runs one uvicorn worker; how the local
  benchmark runs several workers (Prometheus multiprocess mode) is settled in
  step 4.
- **D3 Hosting: strictly $0.** Mixing providers (e.g. free Postgres and free
  Redis from different services) is fine; cold starts are acceptable. The
  comparison must say whether each option needs a card. Prices and limits are
  checked on the live sites in step 5 and quoted with the date checked.
- **D4 Public demo: one shared demo merchant** whose key is published, with
  its own strict per-merchant rate limit. Needs a per-merchant override:
  migration **0006** (0005 is `api_keys`) + a CLI flag.
- **D5 Benchmarks: 100 seeded merchants, real rate limit (burst 20, 10/s
  each), on this machine** (12 CPUs, 7 GB RAM, WSL2, everything in local
  Docker). The deployed free tier gets only a small smoke run, reported
  separately.

- **D6 Demo rate limit (approved 2026-12-21, ADR 0008).** (A) The token
  bucket refills in tokens **per minute** (exact integer units), so a limit
  can be slower than 1/s. (B) The demo merchant gets **burst 10, 6 per
  minute**: worst case ~9.5 MB/day of Neon storage (measured 2.3 KB per
  payment locally), ~105 days to 1 GB. (C) Per-merchant overrides may be
  **looser or stricter** than the default; operator-only, via the CLI.

## Steps

0. **Done.** Save this plan.
1. **Done.** **Metrics.** `src/ledger/metrics.py` + a pure ASGI middleware:
   - `http_requests_total` and `http_request_duration_seconds` (histogram) by
     method, route template and status; `/metrics` itself not counted;
   - `ledger_error_responses_total{status,code}` (409s by code, 429s, ...);
   - `ledger_rate_limit_fail_open_total`;
   - DB pool gauges read from `engine.pool` at scrape time;
   - `GET /metrics`: no merchant auth, no rate limit, optional
     `METRICS_TOKEN`. Tests for all of the above; ADR 0006.
2. **Done.** **Container + observability.** `Dockerfile` (multi-stage uv, non-root, the
   same image for local and deploy). Compose: `api`, Prometheus, Grafana
   (profile), provisioned datasource and a dashboard JSON in `observability/`
   (requests/s, p50/p95/p99, error rate, 429s).
3. **Done.** **Load-test kit** (`loadtest/`): seed CLI (N merchants + customers, keys
   to a gitignored file), `mix.js` (authorize/capture/refund/GET, weights
   stated), `storm.js` (one idempotency key, many VUs: exactly one payment).
   k6 runs from the `grafana/k6` image.
4. **Benchmark + invariants.** Stated VU levels and how load is offered
   (closed loop with `THINK_MS=0` mostly measures 429s: the step 3 smoke run
   with 2 VUs was 92% 429; consider k6 arrival-rate executors). Bigger
   idempotency storm (above the burst of 20); requests/s, p50/p95/p99,
   error rate split 409/429/5xx. `ledger.cli check-invariants` (reusing the
   `tests/integration/invariants.py` logic) after every run.
   `docs/benchmarks.md`: machine, versions, commands, raw k6 summaries.
5. **Deploy.** Fly.io vs Railway vs Render (+ free Postgres/Redis providers)
   at $0, card or no card; recommend one (ADR 0007). Platform config,
   migrations as a release step, health check on `/health` (DB only: Redis
   down = fail open, so it must not fail the check). `docs/runbook.md`
   (deploy, rollback, rotate a key, what to check when things break). A
   "you do" list: accounts, secrets, first deploy. Claude never sees
   credentials.
6. **Public demo** (D4): migration 0006, CLI flag, tests, docs with risks.
7. **README v1:** live URL, measured numbers only, Mermaid architecture
   diagram, run locally, what the tests prove. design.md §12 updated.
8. **Release:** version 1.0.0, `docs/releases/v1.0.0.md`, local annotated
   tag `v1.0.0`. The user pushes it.

## Risks

- Free tiers change often; step 5 quotes what was checked and when.
- WSL2 Docker networking can skew local numbers: warm-up run, and say so in
  benchmarks.md.
- A shared demo key means demo data is visible to every demo user, and the
  append-only ledger only grows.
