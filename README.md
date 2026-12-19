# payment-ledger

> 🚧 **Work in progress (Week 1).** Only accounts, the ledger and balances exist
> so far. Payments, idempotency keys and the "never double-charge" guarantee are
> **not built yet**; see [docs/design.md](docs/design.md) §9 for what's next.

A REST API for merchants to authorise, capture, refund and void card-style
payments, designed so it can never double-charge a customer or lose money,
and proving it with tests. Every money movement is recorded as double-entry
ledger entries that the **database itself** forces to sum to zero; amounts are
integer paise (never floats); balances are derived from the ledger, never
stored; and the ledger is append-only. Built with Python 3.12, FastAPI,
PostgreSQL 16 and SQLAlchemy 2, and tested against real Postgres via
Testcontainers.

## Run locally

Prerequisites: [uv](https://docs.astral.sh/uv/), Docker (with Compose) and `make`.

```bash
make setup     # create .env from .env.example, install dependencies
make up        # start Postgres 16 and wait until it's healthy
make migrate   # create the tables and ledger triggers
make run       # API on http://localhost:8000 (interactive docs at /docs)
```

Try it:

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/v1/accounts -H 'content-type: application/json' -d '{"owner_type":"customer"}'
curl -s localhost:8000/v1/accounts/<id-from-above>/balance
```

## Run the tests

```bash
make test        # all tests; integration tests start their own Postgres container (needs Docker)
make test-unit   # unit tests only, no Docker
make check       # what CI runs: ruff, mypy --strict, all tests
```

Run `make` with no arguments to list every target.

## Endpoints (so far)

| Method | Path | What it does |
| --- | --- | --- |
| `GET` | `/health` | `200` if the database is reachable, else `503` |
| `POST` | `/v1/accounts` | Create a merchant or customer account (INR only) |
| `GET` | `/v1/accounts/{id}/balance` | Balance in paise, computed from ledger entries |

## Docs

- [Design](docs/design.md): problem, data model, why double-entry, integer paise and derived balances
- [ADR 0001](docs/decisions/0001-integer-paise.md): store money as integer paise

## License

[MIT](LICENSE)
