# ADR 0001: Store and transmit money as integer paise

- **Status:** Accepted
- **Date:** 2026-12-19

## Context

- Every amount in this system is money. A rounding error is a real bug: a
  customer is over- or under-charged, or the books stop balancing.
- Amounts cross several boundaries, and each has its own number types:
  - **JSON** (API clients) has one number type and no decimal type. JavaScript
    clients store numbers as 64-bit floats.
  - **Python** has `float`, `int` and `Decimal`.
  - **Postgres** has `REAL/DOUBLE PRECISION` (float), `NUMERIC(p,s)` and `BIGINT`.
- We only support INR for now. INR has 2 decimal places (1 rupee = 100 paise).

## Options considered

1. **Float** (`float` / `DOUBLE PRECISION`)
   - Pro: built in everywhere, easy to write.
   - Con: inexact. `0.1 + 0.2 == 0.30000000000000004`. Errors add up over many
     operations. Not acceptable for money.
2. **Decimal** (`Decimal` / `NUMERIC(12,2)`)
   - Pro: exact. Amounts read naturally (`1299.99`).
   - Con: JSON has no decimal type, so it must travel as a string or risk
     being parsed as a float. It is easy to mix `Decimal` and `float` by
     mistake. Scale and rounding rules must be enforced everywhere.
3. **Integer minor units** (`int` / `BIGINT`, in paise)
   - Pro: exact, fast, simple. One rule: "amounts are whole paise". A JSON
     integer maps straight to a Python `int` and a Postgres `BIGINT`.
   - Con: humans must divide by 100 to read it. Display code must format it.
4. **A money library or custom `Money` type**
   - Pro: carries the currency with the amount and can enforce rules in one place.
   - Con: an extra dependency and abstraction we don't need with one currency.
     It still needs an integer or decimal underneath.

## Decision

- **All money amounts are integers in paise**, in every layer:
  - Database columns are `BIGINT` and named `*_paise` (for example `amount_paise`).
  - Python types are `int`.
  - JSON fields are integers named `*_paise`.
- **Floats are never used for money.** A float in a money path is a bug.
- When Postgres returns a `NUMERIC` (for example from `SUM()`), it is converted
  with `ledger.services.balance.to_paise`, which raises on anything that isn't a
  whole number.
- **Code review rule:** any money field that is not an `int` / `BIGINT` named
  `*_paise` gets rejected.

## Consequences

**Positive**
- Exact arithmetic everywhere. Sums and the sum-to-zero check can never be off
  by a rounding error.
- One simple rule, easy to check in review and with types (`int`).
- `BIGINT` holds up to about ₹9.2 × 10¹⁶, far above any realistic amount.

**Negative**
- **Display:** UIs must format `129999` as `₹1,299.99`. Raw API responses are
  less readable.
- **Other currencies:** "minor unit = 1/100" is not universal. JPY has 0 decimal
  places and KWD has 3. If we add currencies, each needs its own exponent, and
  amounts must always be paired with their currency.
- **JavaScript clients:** JS numbers are exact only up to 2⁵³ − 1
  (9,007,199,254,740,991 paise ≈ ₹90 trillion). That is fine for amounts, but
  very large totals sent to JS clients could lose precision. If that ever
  matters, send them as strings.
- **Input validation:** JSON allows `100.0`. Pydantic's default (lax) mode
  accepts `100.0` for an `int` field. Amount fields (planned, Week 2) must use
  strict integers.

## When to revisit

- We add a second currency, especially one without 2 decimal places.
- We need fractions of a paisa (for example, per-unit fees or interest), which
  integer paise cannot represent.
