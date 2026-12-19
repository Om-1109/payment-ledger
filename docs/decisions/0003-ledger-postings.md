# ADR 0003: Ledger postings for authorize, capture, refund and void

- **Status:** Accepted
- **Date:** 2026-12-19

## Context

- Every money movement is double-entry: the entries for a payment sum to 0
  (deferred trigger, migration 0002), and the ledger is append-only.
- A payment goes through `authorized -> captured -> (partially_)refunded`, or
  `authorized -> voided`. We must decide which of these steps write ledger
  entries, and to which accounts.
- There are only two kinds of account today: `merchant` and `customer`.
  No system accounts (holds, card network, fees).
- The key question: **does authorize post anything?** An authorization
  reserves money on the customer's card, but no money has moved yet.

## Options considered

1. **Authorize posts nothing; capture moves the money** (chosen)
   - Pro: the ledger records only money that actually moved. Balances show
     settled money. Void has nothing to undo. Fewest writes.
   - Con: "money reserved but not yet captured" is not in the ledger; it is
     only in `payments.status`.
2. **Authorize posts a hold** to a new system account
   (customer -A, `customer_holds` +A), and capture/void reverse it.
   - Pro: an "available balance" (balance minus holds) can be derived from the
     ledger alone.
   - Con: needs a third owner type and a system account. Doubles the writes for
     every payment. Void must post a reversal. Adds complexity we don't use yet.

## Decision

Option 1. Postings, for a payment of A paise:

| Action | Entries (`account`, `amount_paise`) | `kind` | Sum |
| --- | --- | --- | --- |
| Authorize | none | - | 0 |
| Capture | customer -A, merchant +A | `capture` | 0 |
| Partial refund of R | merchant -R, customer +R | `refund` | 0 |
| Full refund (rest = A - refunded) | merchant -rest, customer +rest | `refund` | 0 |
| Void (only from `authorized`) | none | - | 0 |

- All entries use the payment's id as `payment_id`. Each movement balances on
  its own, so the per-payment sum is 0 after **any** sequence of operations.
- `ledger_entries.kind` (`capture` | `refund`, VARCHAR + CHECK, migration 0003)
  records why each entry exists, so `GET /v1/payments/{id}` can show it.
- Capture is **full amount only** this week. Refunds are capped at
  `amount_paise - refunded_paise`, checked under the payment's row lock and
  backed by the CHECK `refunded_paise <= amount_paise`.
- `payments.refunded_paise` duplicates information the ledger also holds (the
  sum of refund credits). We keep it because the refund cap must be checked
  under the payment's row lock, cheaply. Tests assert the two always agree.

## Consequences

**Positive**
- Simple, and every movement is visibly balanced.
- After a full refund, both parties are back to 0 (tested).
- Under 100 parallel captures or refunds, the ledger never gets a second
  capture or an over-refund (`tests/integration/test_concurrency.py`).

**Negative**
- No ledger record of authorized-but-uncaptured money. If we need "available
  balance" or hold reporting, we add option 2 then.
- A merchant's balance can go negative after refunds (there is no balance
  check on the merchant). Fine for now; a real system would settle with a
  payout schedule and reserves.
- `refunded_paise` must stay in step with the ledger; only the service writes
  either, in the same transaction.

## Migrations and rollback

- `0003` adds `kind` and the FK `ledger_entries.payment_id -> payments.id`. It
  required an empty ledger (Week 1 rows had no payment and no kind; the ledger
  can't be edited), so the dev database was reset.
- `downgrade()` of 0003 works on an empty ledger (checked by hand: schema is
  identical after a downgrade/upgrade round trip). With real data it would drop
  the `kind` column, i.e. delete information from an append-only table.
  **In production, roll back by writing a new forward migration, not by
  running `downgrade()`.**

## When to revisit

- Partial capture, fees, or a real card network (needs system accounts).
- Holds / available-balance reporting (option 2).
