# Runbook: the public demo deploy

How to deploy, roll back, rotate secrets and debug the demo. The setup and
why it was chosen: [ADR 0007](decisions/0007-hosting.md). Everything here
runs on free plans (no card) with **no real money**: Render Free warns its
free instances are not for production, and this is a demo.

| Piece | Where | Free-plan limits that matter |
|---|---|---|
| API (`ledger-api`) | Render Free web service, Singapore, our Dockerfile, 1 worker | sleeps after 15 min without inbound traffic, ~1 min to wake; 0.1 CPU / 512 MB; 750 instance hours / month per workspace |
| Rate limiter store (`ledger-kv`) | Render Key Value Free (Valkey 8), Singapore, private network only | 25 MB; **no persistence** (a restart wipes it); restarts and maintenance "at any time" |
| Postgres 16 | Neon Free, AWS Singapore, direct endpoint, `verify-full` TLS | compute sleeps after 5 min idle, wakes in ~100s of ms; 100 CU-hours and 1 GB per project; 6-hour restore window |

Config lives in [`render.yaml`](../render.yaml). Secrets live only in the
Render dashboard (`DATABASE_URL`, `METRICS_TOKEN`) and your password manager
(API keys). **Never commit them or paste them into a chat or an issue.**

## First deploy

1. Push `main` to GitHub (Render deploys from the repo).
2. **Neon:** sign up (no card). Create a project in **AWS Singapore** with
   **Postgres 16**. Copy the **direct** connection string (host without
   `-pooler`; Neon wants migrations on a direct connection) and turn it into
   the app's form:
   `postgresql+psycopg://USER:PASSWORD@HOST/DB?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt`
   `verify-full` checks Neon's certificate and host name against the public CAs
   in that file (Debian's `ca-certificates`, in the image and on WSL/Ubuntu; on
   macOS use `/etc/ssl/cert.pem`). Don't use `sslrootcert=system`: the OpenSSL
   bundled with psycopg-binary looks for "system" CAs in a directory that
   doesn't exist on Debian, so every connection fails with `certificate verify
   failed`. Use the same URL from your laptop for the CLI steps below.
3. Generate a metrics token on your machine:
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`
4. **Render:** sign up with GitHub (no card). New → Blueprint → pick the repo.
   Paste `DATABASE_URL` and `METRICS_TOKEN` when asked (they are `sync: false`
   in `render.yaml`, so Render prompts for them and never reads them from git).
5. Check that `ledger-kv` shows **Free**, **Singapore**, policy
   **`allkeys-lru`**. Wait for `ledger-api` to deploy. Its log should show
   Alembic (`Context impl PostgresqlImpl`, `Will assume transactional DDL`,
   one `Running upgrade` line per migration), then `Uvicorn running on
   http://0.0.0.0:10000`.
6. `curl https://<service>.onrender.com/health` → `{"status":"ok","database":"ok"}`.
7. Create a merchant **from your laptop**, straight against Neon:
   `DATABASE_URL='<the Neon URL>' uv run python -m ledger.cli create-merchant`.
   The key is printed once; store it in a password manager.
8. `DATABASE_URL='<the Neon URL>' uv run python -m ledger.cli check-invariants`
   → `ok: no invariant violations` (read-only, one snapshot; safe any time).

## Deploy

Every push to `main` deploys (`autoDeployTrigger: commit`). For each deploy,
Render builds the image, then starts it with `render.yaml`'s
`dockerCommand: /app/bin/migrate-and-serve` (in the image, from `bin/`):
**`alembic upgrade head`, then `exec bin/serve`** (uvicorn on `$PORT`, as PID 1).
Locally the image's CMD is `bin/serve` alone; compose migrates in its
one-shot `migrate` service.

- Keep `dockerCommand` a single path to a script, with no quotes, `&&` or `sh -c`:
  Render doesn't document how it splits the field, and the first deploy's
  inline `/bin/sh -c "alembic … && exec uvicorn …"` reached sh as one quoted
  word (exit 127). `tests/unit/test_start_scripts.py` enforces this.

- A deploy goes live only when `/health` returns 2xx. If that doesn't
  happen within 15 minutes, Render cancels it and keeps the previous
  version serving.
- A **failed migration** exits the container before uvicorn starts, so the
  deploy is cancelled. Alembic runs each migration in a transaction
  (Postgres DDL is transactional), so it leaves nothing half-applied.
- A migration that **succeeds** is applied before the new version is
  healthy, and the old version keeps serving traffic against the new schema
  until the switch. So every migration must work with the previous release's
  code (add a column with a default, never rename or drop in the same
  release). Migrations are forward-only (ADR 0003).
- Changing a `value:` in `render.yaml`: push it, then check on the
  Blueprint page in Render that the change was applied (sync it there if
  not). Changing `DATABASE_URL` / `METRICS_TOKEN`: dashboard → `ledger-api`
  → Environment; save, and make sure a new deploy starts (the running
  process only reads its settings at start-up).

## Roll back

- **Code:** Render dashboard → `ledger-api` → Events / Deploys → pick an
  earlier successful deploy → Rollback. The next push to `main` deploys again,
  so also revert the bad commit (`git revert`) and push.
- **Schema:** there is no down-migration in production (ADR 0003). Rolling
  back code is safe only because migrations are backward-compatible (above).
  If a migration itself was wrong, fix forward with a new migration.
- **Data:** the ledger is append-only: mistakes are fixed with reversing
  entries, never edits. For a disaster, Neon Free keeps a 6-hour instant
  restore history: restore from the Neon console within that window (read
  Neon's restore docs first; whether it restores in place or into a new
  branch decides whether `DATABASE_URL` must change).

## Rotate secrets

- **A merchant's API key** (leaked or routine), from your laptop:
  1. `DATABASE_URL='…' uv run python -m ledger.cli create-key --merchant-id <merchant uuid>`
     prints the new key once; switch the client to it.
  2. `DATABASE_URL='…' uv run python -m ledger.cli revoke-key --key-id <old key_id>`.
     Requests that start after the revoke commits get 401. It can't be undone.
- **`METRICS_TOKEN`:** generate a new one (First deploy, step 3), set it in
  the dashboard (Render redeploys), update whatever scrapes `/metrics`.
- **Neon password:** reset it in Neon's console, then update `DATABASE_URL`
  in the dashboard and redeploy. Between the two, expect `/health` 503 once
  the old password stops being accepted.

## Demo merchant

One merchant whose key is **published** so anyone can try the API, with its
own strict rate limit: **burst 10, 6 per minute** (why, and the risks:
[ADR 0008](decisions/0008-public-demo.md)). From your laptop, with the Neon
URL from First deploy, step 2 (`DATABASE_URL='…'` below):

1. **Create it (once):**
   `DATABASE_URL='…' uv run python -m ledger.cli create-merchant`.
   Note its `merchant_id`. The key is printed once: it will be public, but
   keep a copy (the database only has its hash).
2. **Limit it:**
   `DATABASE_URL='…' uv run python -m ledger.cli set-rate-limit --merchant-id <demo merchant_id> --burst 10 --refill-per-min 6`
   prints the stored row. It applies from the next request.
3. **Check the limit live** (wake the service first: First deploy, step 6).
   Twelve quick reads: expect ten `200`s, then `429`s.
   ```bash
   for i in $(seq 12); do curl -s -o /dev/null -w '%{http_code} ' \
     -H "Authorization: Bearer $DEMO_KEY" \
     https://<service>.onrender.com/v1/accounts/<demo merchant_id>/balance; done; echo
   ```
   A `429` carries `Retry-After: 10` or less (6/min). Every `200` means the
   limit isn't applied: check step 2's output, and `ledger-kv` (fail open).
4. **Publish** the key and merchant id (README, Week 4 step 7). Tell demo
   users to send a fresh UUID as `Idempotency-Key`: all visitors share one
   merchant, so `test` from two people collides (ADR 0008).
5. **Give it to the playground:** in the Render dashboard, set
   `DEMO_API_KEY` on `ledger-api` to the same key (Environment; saving
   restarts the service). Check: https://<service>.onrender.com/playground
   runs all five steps; without the key it says "demo not configured".
   `BASE_URL=https://<service>.onrender.com DEMO_KEY=<key> scripts/demo.sh`
   checks the same flow from a terminal (exit status 0 = all as expected).

**Change the limit:** run step 2 again with new numbers (looser or
stricter). `clear-rate-limit --merchant-id <demo merchant_id>` puts it on
the global default (burst 20, 10/s): **don't** do that for the demo,
whose storage could fill in an estimated day at the default (ADR 0008).

**Rotate the published key** (abuse, or routine): `create-key --merchant-id
<demo merchant_id>`, publish the new key, set it as `DEMO_API_KEY` in the
dashboard (step 5), then `revoke-key --key-id <old key_id>` (Rotate
secrets, above). Revoking before step 5 breaks the playground until then. The limit belongs to the merchant, so the
new key has it already. **Turn the demo off:** revoke its key(s).

**Storage:** at 6/min, someone writing flat out adds an estimated 9.5 MB a
day (the local benchmark's ~1.1 KB per write), up to ~14 MB a day with the
longest idempotency keys (255 characters): 70–105 days to 1 GB (ADR 0008). Neon → usage
shows the size; a jump of tens of MB in a week means the demo is being
hammered: tighten the limit or rotate the key. The ledger can't be emptied:
a full database means Start over.

## When something breaks

Start with: `curl -s -o /dev/null -w '%{http_code} %{time_total}s\n' https://<service>.onrender.com/health`.

| Symptom | Likely cause | What to do |
|---|---|---|
| First request after a quiet spell takes ~1 min | the free service was asleep (15 min idle) | expected; nothing |
| `/health` **503** `{"status":"unavailable","database":"unreachable"}` | Neon unreachable: wrong/rotated `DATABASE_URL`, Neon compute suspended because the **100 CU-hours** ran out, or a Neon incident | Neon console → usage and project status; check `DATABASE_URL` in Render. CU-hours reset monthly. |
| Every request gets **401** | the API key was revoked, or the client sends the wrong one | `create-key` (above) |
| **429** with `Retry-After` | the merchant used its burst (20) and refill (10/s) | expected; retry after the header's seconds |
| Rate limit not applied; log line `Redis unavailable, rate limit not applied (…)` (at most one per interval, with a count of suppressed ones) | `ledger-kv` restarting / under maintenance (free plan) | It fails **open** by design (ADR 0005): requests still succeed. Check `ledger-kv` status in Render. If it lasts, the demo is unprotected: consider pausing `ledger-api`. |
| `ledger_rate_limit_fail_open_total` keeps rising | same | same |
| Every demo request gets **429** with `Retry-After` up to 10 | someone used up the demo merchant's shared bucket (10, then 6/min) | expected; it refills in ≤ 100 s once they stop. If it never stops: Demo merchant → rotate the key |
| Neon storage growing tens of MB a week | the published demo key is being hammered | Demo merchant → tighten the limit or rotate the key |
| **409** `concurrency_conflict` | two requests on the same payment; the lock wait (2 s) ran out | client retries; frequent ones mean a hot payment |
| Deploy log: `/bin/sh: 1: alembic upgrade head && …: not found`, exit **127** | `dockerCommand` was changed back to an inline shell command (Render passed it to sh as one word) | set it to `/app/bin/migrate-and-serve` in `render.yaml` and sync the Blueprint (Deploy, above) |
| Deploy log: `SSL error: certificate verify failed` (Alembic exits) | `DATABASE_URL` has `sslrootcert=system`, or a CA file without Neon's CA | set `sslrootcert=/etc/ssl/certs/ca-certificates.crt` (First deploy, step 2) |
| Deploy log: `does not match host name` | the host in `DATABASE_URL` isn't one Neon's certificate lists (typo, or an IP address) | copy the host from Neon's connection string again |
| Deploy cancelled | migration failed, or `/health` never passed | deploy log: an Alembic traceback means the migration; a settings error (`requires METRICS_TOKEN`, …) means a missing variable |
| Service shows **Suspended** | free instance hours (750/month) or bandwidth used up, **or** Render's "uncommonly high volume" of service-initiated traffic (our Neon queries count) | Render Billing page. Hours reset monthly. For a traffic suspension, Render's documented fix is moving to a paid plan (not $0): stop the demo instead. |

**Metrics:** `curl -s -H "Authorization: Bearer $METRICS_TOKEN" https://<service>.onrender.com/metrics | grep -E '^(http_requests_total|ledger_error_responses_total|ledger_rate_limit_fail_open_total|ledger_db_pool)'`
(without the header: 401). Counters reset whenever the service restarts or
sleeps, since metrics live in process memory (ADR 0006).

**Invariants:** `DATABASE_URL='…' uv run python -m ledger.cli check-invariants`
from your laptop: every payment and the whole ledger, one read-only snapshot.
Exit 1 with a `FAIL:` line lists the first 25 violations; exit 1 with a
traceback means it couldn't connect (check the URL). Run it after anything
odd.

## Weekly checks (5 minutes)

- Render → Billing: free instance hours, bandwidth, build minutes.
- Neon → usage: CU-hours and storage (1 GB). The ledger only grows; the
  demo key's estimated maximum is 9.5–14 MB/day (Demo merchant, above).
- `check-invariants` (above).

## Start over

The ledger is append-only, so a demo database can't be emptied. To reset:
create a new Neon database (or project), put its URL in `DATABASE_URL`, and
redeploy (the start command migrates it), then create a merchant again (and
the demo merchant, with its limit: Demo merchant, steps 1–2; its key changes).
Delete the old database in Neon afterwards.
