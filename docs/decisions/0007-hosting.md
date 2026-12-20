# ADR 0007: Hosting at $0: Railway Free plan (API + Postgres + Redis in one project)

- **Status:** Accepted (2026-12-20)
- **Date:** 2026-12-20
- **Prices and limits checked:** 2026-12-20, on the providers' own pages
  (listed under [Sources](#sources)). Free tiers change often: re-check
  before relying on any number here.

## Context

- Week 4 deploys the API publicly for a demo (D3: **strictly $0**, cold
  starts acceptable, mixing providers allowed). One uvicorn worker (D2).
- The API needs **Postgres** (16 locally; triggers, deferred constraint
  triggers, `gen_random_uuid()`) and **Redis** (the rate limiter, ADR 0005).
  The public demo (D4, step 6) depends on the rate limit really limiting.
- **The user is in India and foreign card verification often fails with
  Indian debit cards**, so options that need no card at all come first.
  Card-required options stay in the comparison, marked **CARD**.
- Measured locally (idle stack after the benchmark, `docker stats`): API
  73 MB RAM, Postgres 180 MB, Redis 12 MB, about 265 MB in all.
- The code already copes with what managed services need: the lock timeout
  is transaction-local (`set_config(..., true)`, so it works behind a
  transaction-mode pooler), `redis.from_url` accepts `rediss://`, and the
  engine uses `pool_pre_ping` (connections dropped by a sleeping database
  are replaced, not failed).

## Options

### App hosting

| | Card? | Free allowance | Sleeps when idle | Migrations before go-live | Health check gates deploy |
|---|---|---|---|---|---|
| **Railway Free** | **No** | $5 of usage / month (≈ 500 MB RAM + 0.25 vCPU around the clock); 1 project, up to 3 services, 0.5 GB RAM each | yes, 5–10 min after its last *outbound* traffic; first request may get a 502 while it wakes | pre-deploy command; a failure stops the deploy. **Free-plan availability not stated** | yes: path check, new deploy goes live only after 2xx (timeout 300 s) |
| Render Free | not stated (docs imply a free service can exist without a payment method) | 750 instance hours / month, 512 MB, 0.1 CPU | yes, after 15 min without inbound traffic; wake takes ~1 min | **no**: pre-deploy command is for paid services only, so migrations would run at container start | not verified (docs page blocked to our fetch) |
| Fly.io Free | **CARD** for the $5 / month; without a card, $1 for 7 days and machines stopped after 5 min of runtime | $5 / month: 3 Machines, 1 Postgres (Developer, $4) | optional (`auto_stop_machines`) | `release_command`; a failure stops the deploy | yes (`http_service.checks`) |
| Koyeb | **CARD** per third-party reports (Feb 2026, $29 pre-authorisation); its pricing page lists no free web instance, though its docs still describe one (Frankfurt / Washington only) | — | after 1 h | — | — |

Render's docs also say plainly: "Do not use them [free instances] for
production applications"; Koyeb's say the same of its free instance.

### Postgres

| | Card? | Free allowance | Catch |
|---|---|---|---|
| **Railway Postgres** (in the same project) | No | from the same $5; 0.5 GB volume | version of the one-click template not stated (we can run the official `postgres:16` image instead); volume backups on Free not stated; sleeps like any service |
| Neon Free | **No** (“permanent, not a trial”) | 1 GB / project, 100 CU-hours / project / month | scales to zero after 5 min (fixed on Free), resumes "within a few hundred milliseconds"; TLS required; Postgres 16 supported; Singapore region; pooler is PgBouncer in transaction mode (migrations should use the direct endpoint); 6-hour restore window |
| Supabase Free | not stated | 500 MB, 2 active projects | **paused after 1 week of inactivity**; no backups |
| Render Postgres Free | not stated | 1 GB | **expires 30 days after creation**, then deleted after a 14-day grace period; no backups |
| Fly Managed Postgres (Developer) | **CARD** | 5 GB, 20 connections, $4 of the $5 | — |

### Redis

| | Card? | Free allowance | Catch |
|---|---|---|---|
| **Railway Redis** (in the same project) | No | from the same $5 | none specific; private network only |
| Upstash Free | not stated for sign-up (a card upgrades you to pay-as-you-go) | 500K commands / **month**, 256 MB, 1 DB | over the limit, "the exceeding commands return an exception"; deleted after ~30 days without requests; how a Lua script is counted is not stated |
| Render Key Value Free | not stated | 25 MB | **no persistence**: data lost on every restart |
| Redis Cloud Free | not stated | 30 MB | card, Lua and TLS on free not stated |

**Why the Redis quota matters here:** the rate limiter **fails open** on
Redis errors (ADR 0005). With Upstash, once the 500K monthly commands are
used (about 500K requests, fewer if a script counts per call), Redis returns
errors and **the rate limit silently switches off** for the rest of the
month: exactly what the public demo must not do. A Redis billed from the
same budget as the app has no separate quota to exhaust.

## Decision

**Railway Free plan, one project, three services: the API (our Docker
image), Postgres (the official `postgres:16` image on a volume) and Redis,
talking over Railway's private network.**

- **No card** at any step, and one account instead of three.
- **Migrations before go-live:** a pre-deploy command
  (`alembic upgrade head`); if it fails, the deploy stops. If the Free plan
  turns out not to offer it, fall back to running migrations at container
  start, before uvicorn (one instance only, so no race).
- **Health check gates the deploy:** `/health` (DB only; Redis down = fail
  open, so it must not fail the check).
- **Budget:** ~265 MB measured × $10 / GB-month ≈ $2.65 / month for RAM if
  nothing ever sleeps (likely: the pool keeps DB connections open), plus a
  little CPU and $0.08 for the volume. Inside $5, with margin; measured
  locally, so the first week's usage on Railway's dashboard is the real
  check.

**Runner-up, if Railway does not work out:** Render Free (API) + Neon
(Postgres, Singapore, direct endpoint) + Railway or Upstash Redis. No card,
but three accounts, migrations at container start, a ~1 minute cold start,
and the Upstash quota risk above if Upstash is used.

## Consequences

- **When the $5 runs out, all services stop until the next billing cycle**
  (Railway: "your services stop until the next billing cycle or until you
  upgrade"). The demo is down, not billed. Runbook: check usage weekly.
- **Data is not durable**: volume backups on Free are not stated, and the
  demo ledger is append-only and only grows (0.5 GB volume). Acceptable for
  a demo with no real money; the runbook says how to start over.
- **Cold starts**: a slept service's first request may return 502 while it
  wakes. Acceptable (D3).
- **Region**: Railway Free's region is not stated on the pages read; it
  will be whatever the account gets, and latency from India is measured in
  the step 5 smoke run, not promised.
- Step 5b still adds `$PORT`, tested TLS connection strings (`sslmode`,
  `rediss://`: needed by the runner-up, harmless here) and
  `ENVIRONMENT=production`, which refuses to start without `METRICS_TOKEN`.

## To verify at sign-up (you do; not stated on the pages read)

1. Sign-up works with **no card** (stated) from India. Railway's trial
   docs mention a "Full Trial" with GitHub verification and a "Limited
   Trial" with restricted outbound networking: check which one the account
   gets.
2. **Pre-deploy command** is available on the Free plan.
3. Postgres and Redis fit the **3-service** cap (they do even if they count:
   API + Postgres + Redis = 3).
4. The **region** the project runs in.

## Sources

Checked 2026-12-20:

- Railway: https://railway.com/pricing, https://docs.railway.com/pricing/free-plan,
  https://docs.railway.com/reference/pricing/plans, https://docs.railway.com/reference/app-sleeping,
  https://docs.railway.com/reference/healthchecks, https://docs.railway.com/guides/pre-deploy-command,
  https://docs.railway.com/reference/backups, https://docs.railway.com/networking/private-networking
- Render: https://render.com/pricing, https://render.com/docs/free, https://render.com/docs/deploys
  (https://render.com/docs/health-checks could not be fetched)
- Fly.io: https://docs.fly.io/about/pricing, https://docs.fly.io/about/free-plan,
  https://docs.fly.io/reference/configuration
- Koyeb: https://www.koyeb.com/pricing, https://www.koyeb.com/docs/reference/instances;
  card requirement from third-party reports, e.g. https://www.srvrlss.io/provider/koyeb/
- Neon: https://neon.com/pricing, https://neon.com/faqs/free-plan-limits-and-quotas,
  https://neon.com/docs/connect/connection-pooling, https://neon.com/docs/introduction/regions,
  https://neon.com/docs/postgresql/postgres-version-policy, https://neon.com/docs/connect/connect-securely,
  https://neon.com/docs/introduction/scale-to-zero
- Supabase: https://supabase.com/pricing, https://supabase.com/docs/guides/platform/billing-faq
- Upstash: https://upstash.com/pricing/redis, https://upstash.com/docs/redis/help/faq
- Redis Cloud: https://redis.io/pricing/
