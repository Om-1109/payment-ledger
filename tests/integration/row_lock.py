"""Hold a payment's row lock from another connection, without risking a hang.

The holder runs in its own thread and lets go when the ``with`` ends, or after
``HOLD_AT_MOST_S`` at the latest. A test that checks "the request gives up
waiting" then *fails* if the timeout is missing (the request waits, gets the
row, and succeeds) instead of hanging forever, which it would if the lock
were held on a connection in the test's own thread.
"""

import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, text

HOLD_AT_MOST_S = 10.0


@contextmanager
def row_locked(engine: Engine, payment_id: uuid.UUID) -> Iterator[None]:
    """Hold ``FOR UPDATE`` on the payment, in its own thread and connection,
    until the ``with`` ends or ``HOLD_AT_MOST_S`` passes."""
    locked, release = threading.Event(), threading.Event()
    errors: list[BaseException] = []

    def hold() -> None:
        try:
            with engine.connect() as conn:
                conn.execute(
                    text("SELECT 1 FROM payments WHERE id = :id FOR UPDATE"), {"id": payment_id}
                )
                locked.set()
                release.wait(HOLD_AT_MOST_S)
                conn.rollback()
        except BaseException as exc:  # surfaced below, not lost in the thread
            errors.append(exc)
            locked.set()

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert locked.wait(HOLD_AT_MOST_S), "holder never got the lock"
    try:
        yield
    finally:
        release.set()
        thread.join(HOLD_AT_MOST_S)
    assert not errors, errors
