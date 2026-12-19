"""FastAPI application factory.

Run with: uvicorn ledger.main:create_app --factory
A factory (instead of a module-level ``app``) means importing this module
never touches the database or reads settings, and tests can build an app
pointed at their own Postgres container.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from ledger.api import accounts, health, payments
from ledger.api.errors import install_error_handlers
from ledger.config import Settings, get_settings
from ledger.db.session import make_engine, make_session_factory


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
        )
        app.state.session_factory = make_session_factory(engine)
        app.state.settings = settings
        yield
        engine.dispose()  # close pooled connections on shutdown

    app = FastAPI(title="payment-ledger", version="0.1.0", lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(accounts.router)
    app.include_router(payments.router)
    return app
