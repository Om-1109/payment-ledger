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
# Migrations run from the same image: compose's one-shot `migrate` service
# locally; on the deploy, bin/migrate-and-serve before the server starts.
COPY alembic.ini ./
COPY alembic ./alembic
# Start scripts (bin/serve = CMD, bin/migrate-and-serve = Render's
# dockerCommand). --chmod so they run whatever mode git checked them out with.
COPY --chmod=0755 bin ./bin

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER app
# The port to listen on: $PORT if the platform sets one (Render sets 10000),
# else 8000 (compose, local runs).
EXPOSE 8000

# /health checks the database (503 if unreachable). urlopen raises on a
# non-2xx, so the exit code is non-zero. slim has no curl; Python is enough.
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '8000')}/health\", timeout=2)"]

# bin/serve: one uvicorn worker on ${PORT:-8000}, exec'd so it is PID 1.
# Exec form, no shell of Docker's own in between.
CMD ["/app/bin/serve"]
