# ADR 0008: A public demo with one shared, published API key and its own strict rate limit

- **Status:** Accepted (2026-12-21). The mechanism is built and tested
  (Week 4 steps 6.1–6.4). Creating the demo merchant on the live database
  is the operator's job ([runbook](../runbook.md#demo-merchant)); publishing
  its key in the README is **planned** (step 7).
- **Date:** 2026-12-21

## Context

- The API is live on free tiers ([ADR 0007](0007-hosting.md)). A reviewer
  should be able to try it with `curl` in a minute, without asking for a key.
- Every `/v1` route needs a merchant API key ([ADR 0004](0004-merchant-api-keys.md)),
  and merchants are created only by the admin CLI.
- **The binding constraint is storage, not traffic.** The ledger is
  append-only (no DELETE, ADR 0003) and Neon Free gives 1 GB per project.
  Measured on the local benchmark database (2026-12-21): **132 MB for
  60,171 payments ≈ 2.3 KB per payment**, every table and index included,
  with 122,666 stored idempotency keys, i.e. **≈ 1.1 KB per write request**.
  Local Postgres, not Neon (whose storage accounting may differ): an
  estimate, which the weekly check verifies.
- At the global default limit (burst 20, 10/s), one script holding a
  published key could write ~950 MB a day: the database would be full in
  about **a day**. Even 1 request/s, the slowest the Week 3 bucket could
  express, fills it in about **10 days**.

## Decision

1. **One demo merchant, one published key.** Created with the CLI like any
   merchant. No new code path, no "demo mode" in the API: the demo is
   ordinary data.
2. **Its own rate limit: burst 10, refill 6 per minute** (one request every
   10 s, sustained), stored in `merchant_rate_limits` (migration 0006) and
   set with `ledger.cli set-rate-limit`. Someone writing flat out sends
   6 × 60 × 24 = 8,640 writes a day. **Estimates**, not measurements: at
   the benchmark's ~1.1 KB per write (idempotency keys of ~25 characters)
   that is **≈ 9.5 MB/day, ~105 days to 1 GB**; with the longest keys
   allowed (255 characters, stored in the row and again in its unique
   index, ~0.5 KB more per write) **≈ 14 MB/day, ~70 days**. Either way
   the weekly check sees it months ahead.
3. **Refill counted per minute.** The bucket stores tokens in units of
   1/60,000,000 token, so any whole number per minute is exact (step 6.2);
   per second could not go below 1/s.
4. **Overrides are operator-only and may be looser or stricter** than the
   default. They are never settable through the API (a merchant could raise
   its own limit) and they bind the merchant, not the key, so a rotated key
   keeps the limit.
5. **Read with the key, in the same query** (a LEFT JOIN in auth): no extra
   round trip on any request; a change applies from the next request.

## Consequences and risks

- **A visitor sees 10 quick requests, then one every 10 s**, enough to
  authorize, capture, refund and read a payment by hand.
- **The bucket is shared.** One visitor (or script) can use it up, and
  then everyone gets 429 until it refills. That is the price of a key that
  needs no sign-up; the alternative (a key per visitor) needs a sign-up flow.
- **Demo data is shared with whoever knows an id.** Any key holder can read,
  capture, refund or void any demo payment **whose UUID they know**. There
  is no list endpoint and UUIDs are random, so in practice that is the
  visitor who created it. Nothing real is stored: no names, no free-text
  fields, no real money.
- **One idempotency namespace for all visitors.** Two visitors who send the
  same `Idempotency-Key` (e.g. `test`) collide: with the same body the
  second gets the first's stored response (including its payment id), with
  a different body a 422 `idempotency_key_reused`. The demo instructions
  must say: use a fresh UUID as the key. The key is the only free text
  stored (printable, at most 255 characters).
- **Fail open.** If Render Key Value is down, the limiter lets everything
  through (ADR 0005), the demo merchant included. Free Key Value can restart
  "at any time"; the runbook says to watch `ledger_rate_limit_fail_open_total`
  and pause the service if an outage lasts. Magnitude (estimated, not
  measured on Render): at the local benchmark's ~100 requests/s, an abuser
  during an outage could fill Neon's 1 GB in about 2.5 hours; the 0.1-CPU
  instance is slower, so hours to about a day. Failing closed for merchants
  with their own limit is planned for v1.1.
- **Unauthenticated requests are not limited.** The limiter needs a
  merchant, so it runs after auth; requests with no key or an unknown key
  (401, one indexed lookup each) are not counted. This predates the demo
  (the URL is public anyway) and writes nothing. Per-IP limits stay
  **planned** (ADR 0005).
- **Abuse response:** tighten the limit (`set-rate-limit`), rotate the
  published key (`create-key`, publish, `revoke-key`), or revoke it to turn
  the demo off. A full database means "Start over" (new Neon database):
  the ledger can't be emptied.
- **Render may suspend a free service for unusual traffic** (ADR 0007).
  Being limited to 10 + 6/min, the demo merchant can't cause that by
  itself; 401 floods could.

## Alternatives considered

- **No public key** (reviewers ask for one): no storage risk, but most
  reviewers won't ask. Rejected: the point of a live demo is trying it.
- **A key per visitor** (a sign-up endpoint): isolates visitors, but adds
  an unauthenticated write path, which is a bigger abuse surface than one
  limited key. Rejected for now.
- **Keep per-second refill, rely on monitoring:** no Lua change, but an
  estimated 10 days to full. Rejected: the limit that matters here was the
  one the old unit couldn't express.
- **A daily quota** (e.g. 1,000 writes/day) on top of the bucket: a hard
  storage bound, but a second mechanism and new state. Not needed while
  6/min already bounds growth to an estimated 9.5–14 MB/day.
