# Developer shortcuts. Run `make` (or `make help`) to list targets.
# Every target is a thin wrapper around one documented command, so you can
# always run the underlying command directly.

.DEFAULT_GOAL := help
.PHONY: help setup up down migrate run image stack test test-unit lint fmt typecheck check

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
