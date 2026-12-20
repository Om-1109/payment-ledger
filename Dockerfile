# syntax=docker/dockerfile:1
# One image for local runs (docker compose --profile app) and the deploy.
# Two stages: the builder has uv and resolves dependencies; the runtime stage
# gets only the finished virtualenv, so uv, caches and build files stay out.

FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

# ---------------------------------------------------------------- builder
FROM python:3.12-slim-trixie AS builder
COPY --from=uv /uv /usr/local/bin/uv

# Compile .pyc at build time (faster start, read-only at runtime); copy files
# out of the cache mount instead of hard-linking; use this image's Python.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first, from the lockfile only: this layer is reused until
# uv.lock changes, so editing src/ doesn't reinstall everything.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

# Then the project itself, installed (not editable) into site-packages, so
# the runtime stage doesn't need src/.
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# ---------------------------------------------------------------- runtime
FROM python:3.12-slim-trixie AS runtime

# Non-root: a bug in the app can't write to the image or bind ports < 1024.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
# Migrations run from the same image (compose's `migrate` service, and the
# deploy's release step), never automatically at API start-up.
COPY alembic.ini ./
COPY alembic ./alembic

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER app
# The port to listen on: $PORT if the platform sets one (Railway, Render, ...),
# else 8000 (compose, local runs).
EXPOSE 8000

# /health checks the database (503 if unreachable). urlopen raises on a
# non-2xx, so the exit code is non-zero. slim has no curl; Python is enough.
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '8000')}/health\", timeout=2)"]

# One worker: metrics live in process memory (ADR 0006, Week 4 D2).
# sh -c to read $PORT; `exec` makes uvicorn PID 1, so it gets SIGTERM from the
# platform and shuts down cleanly (finishing in-flight requests).
CMD ["sh", "-c", "exec uvicorn ledger.main:create_app --factory --host 0.0.0.0 --port \"${PORT:-8000}\""]
