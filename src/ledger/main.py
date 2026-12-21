"""FastAPI application factory.

Run with: uvicorn ledger.main:create_app --factory
A factory (instead of a module-level ``app``) means importing this module
never touches the database or reads settings, and tests can build an app
pointed at their own Postgres container.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version

from fastapi import FastAPI

from ledger.api import accounts, docs, health, metrics, payments, playground
from ledger.api.errors import install_error_handlers
from ledger.api.ratelimit import RateLimiter
from ledger.config import Settings, get_settings
from ledger.db.session import make_engine, make_session_factory
from ledger.metrics import Metrics, MetricsMiddleware
from ledger.ratelimit import BucketLimit, TokenBucket, make_redis


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    # Built here, not in the lifespan: the middleware needs it when the app
    # is assembled. Only the pool (created in the lifespan) is attached later.
    app_metrics = Metrics()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
        )
        app.state.session_factory = make_session_factory(engine)
        app_metrics.pool.engine = engine
        app_metrics.pool.max_connections = settings.db_pool_size + settings.db_max_overflow
        app.state.settings = settings
        # The client connects lazily, so startup never waits on (or fails
        # because of) Redis: a Redis outage only means "fail open" (ADR 0005).
        redis_client = make_redis(settings) if settings.rate_limit_enabled else None
        app.state.rate_limiter = (
            RateLimiter(
                TokenBucket(
                    redis_client,
                    BucketLimit.per_second(
                        settings.rate_limit_burst, settings.rate_limit_refill_per_s
                    ),
                ),
                fail_open_counter=app_metrics.rate_limit_fail_open,
            )
            if redis_client is not None
            else None
        )
        try:
            yield
        finally:
            if redis_client is not None:
                redis_client.close()
            engine.dispose()  # close pooled connections on shutdown

    # The version comes from pyproject.toml via the installed package, so
    # /openapi.json and /docs can never disagree with the release.
    app = FastAPI(
        title="payment-ledger",
        version=version("payment-ledger"),
        description=docs.description(settings),
        lifespan=lifespan,
    )
    app.state.metrics = app_metrics
    app.add_middleware(MetricsMiddleware, metrics=app_metrics)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(playground.make_router(settings))
    app.include_router(metrics.router)
    app.include_router(accounts.router)
    app.include_router(payments.router)
    return app
