"""Engine and session plumbing.

Transaction rule: one request = one transaction. Endpoints that write wrap
their work in ``with session.begin():`` so the COMMIT (and therefore any
deferred-trigger error) happens *inside* the handler, before a response is
built. A client is never told 201 for something that failed to commit.
"""

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def make_engine(database_url: str, pool_size: int = 5, max_overflow: int = 10) -> Engine:
    return create_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,  # drop dead pooled connections instead of failing a request
        connect_args={"connect_timeout": 3},  # /health must not hang if the DB is gone
    )


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    # expire_on_commit=False: objects stay readable after commit, so we can
    # serialise the created row without a second SELECT.
    return sessionmaker(engine, expire_on_commit=False)


def get_session(request: Request) -> Iterator[Session]:
    """FastAPI dependency: a Session per request, always closed afterwards."""
    factory: sessionmaker[Session] = request.app.state.session_factory
    with factory() as session:
        yield session
