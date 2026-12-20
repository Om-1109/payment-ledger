# ADR 0004: Merchant authentication with API keys, stored as sha256

- **Status:** Accepted
- **Date:** 2026-12-20

## Context

- Today a merchant identifies itself by putting `merchant_id` in the request
  body or query. Anyone who knows a merchant's id can act as that merchant.
- Our callers are **merchant servers**, not browsers. There is no human login
  step.
- Revoking access must work straight away, e.g. when a key leaks.
- Every request already does a DB transaction, so one extra indexed lookup
  per request is cheap.

## Options considered

1. **JWT** (signed tokens, checked without the DB)
   - Pro: no DB lookup to authenticate.
   - Con: there is no login step for a token to come from, so we would still
     need a long-lived secret to obtain tokens. A JWT stays valid until it
     expires. Revoking it early needs a denylist, and that is a DB lookup
     anyway.
2. **API keys stored in plaintext**
   - Pro: simplest.
   - Con: a database leak (backup, replica, SQL injection) hands out working
     keys for every merchant.
3. **API keys hashed with bcrypt or argon2**
   - Pro: the standard for passwords.
   - Con: slow, salted hashes can't be found through an index. You need to
     store a lookup prefix, fetch by it, then verify (~50-100 ms of CPU on
     every request, by design). The slowness protects *low-entropy* secrets
     from guessing. A 256-bit random key has nothing to guess.
4. **API keys hashed with sha256** (chosen)
   - Pro: a leaked hash can't be reversed, because brute-forcing 2^256 keys
     is infeasible. The hash is looked up through a UNIQUE index in one step.
   - Con: only safe because the key is long and random. It would be wrong for
     user-chosen secrets.
5. **HMAC-sha256 with a server-side secret ("pepper")**
   - Pro: a leaked table alone is useless even in theory.
   - Con: one more secret to manage and rotate, for little gain over option
     4 at 256 bits. **Planned** if we ever need it.

## Decision

Option 4.

- **Format:** `sk_` + `secrets.token_urlsafe(32)` = 46 characters, 256 random
  bits. `sk_` makes keys easy to recognise (also for secret scanners).
- **Stored** (`api_keys`, migration `0005`): `key_hash` = sha256 hex of the
  whole key (UNIQUE), `prefix` = `sk_` + the next 8 characters (to recognise
  a key in lists and logs), `merchant_id`, `created_at`, `revoked_at`. The
  plaintext is shown once, when the key is created, and can't be recovered.
- **Lookup:** hash the presented key, then
  `WHERE key_hash = ? AND revoked_at IS NULL`. We compare hashes in an index,
  not secrets in Python, so there is no string comparison to time.
- **Revocation is one-way:** a trigger allows only one change, setting
  `revoked_at` once, from NULL. Un-revoking, editing a key, DELETE and
  TRUNCATE are rejected (SQLSTATE `23001`). The table is a full history of
  every key issued. `revoke_key()` locks the row (`FOR UPDATE`), so two
  concurrent revokes give "already revoked" (409), not a DB error (tested).
- **Issuing keys:** an admin CLI, `python -m ledger.cli` with
  `create-merchant`, `create-key --merchant-id` and `revoke-key --key-id`. Each
  command is one transaction, and a key is printed only *after* COMMIT, so you
  never see a key that wasn't saved.
- "The account is a merchant, not a customer" is checked in the service,
  as for payments. The FK only proves the account exists.
- **Using the key** (Week 3 step 6): every `/v1` route requires
  `Authorization: Bearer <key>`. The lookup runs in its own read-only
  transaction before the handler's write transaction. The merchant comes
  from the key, never from the request: a `merchant_id` in a body is a 422.
  The audit actor is `api_key:<key_id>`. Missing credentials give 401 +
  `WWW-Authenticate: Bearer`; unknown, malformed or revoked keys give 401 +
  `WWW-Authenticate: Bearer error="invalid_token"` (RFC 6750), all with the
  same message.

## Consequences

**Positive**
- Revoking takes effect for every request that starts after the revoke
  commits, with no cache to wait out.
- A database leak doesn't leak usable keys.
- A merchant can hold several keys, so keys can be rotated without downtime
  (issue a new key, deploy it, revoke the old one).

**Negative**
- One indexed lookup per request.
- Keys can't be shown again. A merchant who loses one must get a new one.
- **Planned (not done yet):**
  - no per-key scopes or expiry;
  - no `last_used_at`;
  - no admin API (the CLI needs DB access);
  - no per-IP limit on failed lookups (see the Week 3 plan's risks).

## Migrations and rollback

- `0005` creates `api_keys`, its trigger function and two triggers.
- `downgrade()` drops them. It was checked with a downgrade/upgrade round trip
  on the empty dev table, plus `alembic check`. With real keys, a downgrade
  would delete every key, locking every merchant out. **In production, roll
  back with a new forward migration**, as with ADR 0003.
