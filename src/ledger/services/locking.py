"""Bounded lock waits, scoped to one statement (Week 3 step 9, D6).

``lock_timeout`` makes Postgres give up waiting for a lock with SQLSTATE
55P03 (lock_not_available) instead of waiting for as long as the holder
takes. It only counts time spent *waiting for a lock*; a query that is merely
slow is not cancelled (that would be ``statement_timeout``).

``local_lock_timeout`` sets it for the statements inside the ``with`` and then
puts back the previous value, so later lock waits in the same transaction
(FK key-share locks, the deferred trigger at COMMIT) don't inherit a deadline
nobody chose for them.

If a statement inside fails, the value is not restored: the transaction is
aborted and will be rolled back, and the setting goes with it (``is_local``).
"""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import func, select
from sqlalchemy.orm import Session

LOCK_NOT_AVAILABLE = "55P03"


@contextmanager
def local_lock_timeout(session: Session, timeout_ms: int) -> Iterator[None]:
    # set_config(..., is_local=true) == SET LOCAL, but takes bind parameters.
    previous = session.scalar(select(func.current_setting("lock_timeout")))
    session.execute(select(func.set_config("lock_timeout", f"{timeout_ms}ms", True)))
    yield
    session.execute(select(func.set_config("lock_timeout", previous, True)))
