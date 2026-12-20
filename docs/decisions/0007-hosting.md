# ADR 0007: Hosting at $0: Render Free (API + Key Value) and Neon Free (Postgres), in Singapore

- **Status:** Accepted, revised the same day (2026-12-20). First accepted
  choice, Railway Free, **rejected at sign-up**: see [Revision](#revision-railway-rejected).
- **Date:** 2026-12-20
- **Prices and limits checked:** 2026-12-20, on the providers' own pages
  (listed under [Sources](#sources)). Free tiers change often: re-check
  before relying on any number here.

## Revision: Railway rejected

The first version of this ADR chose Railway's Free plan. When the user went
to sign up, **their Railway account's trial had already expired and Railway
offered only the paid Hobby plan** ($5/month, needs a payment method). That
fails D3 ($0) and the no-card constraint, so the decision moved to the
runner-up below, and Redis was re-chosen (the runner-up had no answer for
it). The Railway research is kept as it was, because it is why Railway was
first choice and the gap ("Free plan" in the docs vs. what an existing
account is offered) is itself worth remembering.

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
| **Render Key Value Free** (same workspace and region as the API) | not needed (free services run without a payment method; see Render below) | 25 MB RAM, 50 connections, **no command quota stated** | runs **Valkey 8** ("a fork of Redis version 7.2.4 ... a drop-in replacement"); **no persistence**: "whenever an instance restarts, all of its data is lost"; may be restarted or under maintenance "at any time"; one per workspace; reachable from a free web service over the private network (internal URL) |
| Redis Cloud Free | not stated | 30 MB | card, Lua and TLS on free not stated |

**Why the Redis quota matters here:** the rate limiter **fails open** on
Redis errors (ADR 0005). With Upstash, once the 500K monthly commands are
used (about 500K requests, fewer if a script counts per call), Redis returns
errors and **the rate limit silently switches off** for the rest of the
month: exactly what the public demo must not do. A Redis billed from the
same budget as the app has no separate quota to exhaust.

## Decision

**Render Free web service (our Docker image) + Render Key Value Free
(Redis-compatible) + Neon Free (Postgres 16), all in Singapore.**

- **No card** anywhere. Render: free services run without a payment
  method (on hitting a monthly limit, "If you haven't added a payment
  method, Render instead suspends all of your Free services"). Neon: "no
  credit card required".
- **Singapore** is the closest region to India both offer (Render:
  oregon, ohio, virginia, frankfurt, singapore; Neon: `aws-ap-southeast-1`).
  Render's private network is per region, and the API must be in the same
  region as Key Value to reach it.
- **Postgres on Neon, not Render**: Render's free Postgres is deleted after
  30 days (+14 days' grace). Neon's free plan is permanent, Postgres 16 is
  supported, TLS is required. The app connects to Neon's **direct**
  endpoint (not the `-pooler` one): Neon says to run migrations over a
  direct connection, one process with a pool of 5 (+10 overflow) is far
  below Neon's 112 connections at 0.25 CU, and it avoids the pooler's
  session-state caveats altogether.
- **Redis = Render Key Value Free**, because of how the rate limiter fails
  (below).
- **Migrations at container start**, before uvicorn: Render's pre-deploy
  command is for paid services only. Alembic runs each migration in a
  transaction (Postgres DDL is transactional), and a failure exits the
  container, so the new deploy never passes its health check; Render then
  "cancels the deploy and continues routing traffic to your service's
  existing instances". One instance, so no two migrators race.
- **Health check `/health` gates every deploy** (HTTP health checks are
  available to web services; DB only, so Redis down does not fail it).

### Why Render Key Value and not Upstash: how each one fails

The rate limiter **fails open**: when Redis errors, the request is allowed
and `ledger_rate_limit_fail_open_total` goes up (ADR 0005). So the question
for each Redis is not "how often is it down" but "can it be down for a long
time without anyone noticing":

- **Upstash Free:** 500K commands a month, then "the exceeding commands
  return an exception". Every request after that fails open: **the rate
  limit is off for the rest of the month, silently**, and anyone hammering
  the public demo can trigger it on purpose (500K requests). Not acceptable
  for the demo (D4).
- **Render Key Value Free:** no command quota on the pages read. It fails
  in two short ways instead: (1) a restart or maintenance makes it
  unreachable for a while, and requests fail open for those seconds; (2) a
  restart **wipes every bucket**, so each merchant gets one fresh burst (20
  requests) early. Both are bounded and visible on the fail-open counter.
  Not quota-driven, so not something an attacker can switch on.
- **Redis Cloud Free:** 30 MB; card, Lua and TLS not stated on the pricing
  page; reached over the public internet (more service-initiated traffic,
  below). No reason to prefer it.

Eviction: Key Value's memory policy must be **`allkeys-lru`**, not
`noeviction`. With `noeviction` a full 25 MB instance answers writes with
an error, which would fail open; with `allkeys-lru` it drops the least
recently used buckets (a dropped bucket restarts full, the same as after a
restart). Each bucket also expires once it would be full again.

## Consequences

- **Cold starts:** the API spins down after 15 minutes without inbound
  traffic and takes "about one minute" to wake; Neon's compute suspends
  after 5 minutes (fixed on Free) and resumes "within a few hundred
  milliseconds". Accepted (D3).
- **Small CPU:** a free instance is 0.1 CPU / 512 MB. The benchmark's ~100
  req/s needed about one core, so expect roughly a tenth of that; the step 5
  smoke run measures it.
- **Monthly limits:** 750 free instance hours per workspace (one service
  running all month is 744 h; spun-down time doesn't count), Neon 100
  CU-hours per project (400 h at 0.25 CU; less than a month if the compute
  never suspends), outbound bandwidth and build minutes. Past a limit,
  free services are suspended until the next month, not billed.
- **Render may suspend a free web service that "initiates an uncommonly
  high volume of traffic over the public internet"**, and "accessing an
  external database" is one of its examples: every Neon query counts. No
  threshold is given. Demo traffic is small; the runbook says what to do
  if it happens.
- **Redis data is disposable** (see above). **Postgres data** keeps Neon's
  6-hour restore window and nothing more; the demo ledger is append-only
  and only grows (1 GB per project).
- Free instances: "Do not use them for production applications" (Render).
  This is a demo with no real money, and the README will say so.

## To verify at sign-up (you do; not stated on the pages read)

1. Render and Neon sign-up from India with **no card**.
2. The Render Key Value **free** plan offers the `allkeys-lru` policy.
3. Neon Free lets you pick **Postgres 16** and **Singapore**.

## Sources

Checked 2026-12-20:

- Railway: https://railway.com/pricing, https://docs.railway.com/pricing/free-plan,
  https://docs.railway.com/reference/pricing/plans, https://docs.railway.com/reference/app-sleeping,
  https://docs.railway.com/reference/healthchecks, https://docs.railway.com/guides/pre-deploy-command,
  https://docs.railway.com/reference/backups, https://docs.railway.com/networking/private-networking
- Render: https://render.com/pricing, https://render.com/docs/free, https://render.com/docs/deploys,
  https://render.com/docs/key-value, https://render.com/docs/private-network,
  https://render.com/docs/health-checks, https://render.com/docs/regions,
  https://render.com/docs/blueprint-spec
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
