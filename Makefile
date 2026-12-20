# Developer shortcuts. Run `make` (or `make help`) to list targets.
# Every target is a thin wrapper around one documented command, so you can
# always run the underlying command directly.

.DEFAULT_GOAL := help
.PHONY: help setup up down migrate run image stack seed k6-mix k6-storm bench-ramp bench check-invariants test test-unit lint fmt typecheck check

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

setup: ## First-time setup: create .env from the example (if missing), install deps
	@test -f .env || (cp .env.example .env && echo "created .env from .env.example")
	uv sync

up: ## Start Postgres and Redis and wait until they are healthy
	docker compose up -d --wait

down: ## Stop all services, incl. the stack (data is kept in the volumes)
	docker compose --profile app --profile obs down

migrate: ## Apply all Alembic migrations to the dev database
	uv run alembic upgrade head

run: ## Run the API with auto-reload on http://localhost:8000
	uv run uvicorn ledger.main:create_app --factory --reload

image: ## Build the API image (same image locally and on the deploy)
	docker build --tag payment-ledger:local .

stack: ## Run DB, Redis, migrations, API, Prometheus and Grafana in containers
	docker compose --profile app --profile obs up -d --build --wait

seed: ## Seed load-test merchants (MERCHANTS=100 CUSTOMERS=5) -> loadtest/keys.json
	uv run python -m loadtest.seed --merchants $(or $(MERCHANTS),100) --customers $(or $(CUSTOMERS),5)

# k6 runs as your uid: keys.json is mode 0600, so the image's own user can't read it.
K6 = docker compose run --rm --user "$$(id -u):$$(id -g)" -e VUS -e DURATION -e THINK_MS -e MERCHANT \
	-e EXECUTOR -e RATE -e MAX_VUS -e BURST -e REFILL_PER_S k6

k6-mix: ## Mixed workload against `make stack` (VUS=10 DURATION=30s THINK_MS=0)
	$(K6) run mix.js

k6-storm: ## One Idempotency-Key, VUS=20 concurrent requests: exactly one payment
	$(K6) run storm.js

bench-ramp: ## Benchmark phase 1 (~7 min): stepped ramp, prints capacity -> docs/benchmarks/raw/
	loadtest/bench.sh ramp

bench: ## Benchmark phase 2 (~10 min): mix at 50/90/150% of CAPACITY (it/s), limiter, storms
	@test -n "$(CAPACITY)" || (echo "usage: make bench CAPACITY=<it/s from make bench-ramp>" && exit 2)
	loadtest/bench.sh run $(CAPACITY)

check-invariants: ## Check every payment + the ledger sum in the running stack (read-only; ARGS="--merchant-id <uuid>")
	docker compose exec api python -m ledger.cli check-invariants $(ARGS)

test: ## Run all tests (integration tests need Docker)
	uv run pytest

test-unit: ## Run unit tests only (no Docker needed)
	uv run pytest -m "not integration"

lint: ## Lint and check formatting (no changes made)
	uv run ruff check .
	uv run ruff format --check .

fmt: ## Auto-fix lint issues and format code
	uv run ruff check --fix .
	uv run ruff format .

typecheck: ## Run mypy (strict)
	uv run mypy

check: lint typecheck test ## Everything CI runs
