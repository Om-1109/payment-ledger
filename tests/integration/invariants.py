"""Test helper: assert the ledger invariants (``ledger.invariants``) hold.

The checks live in the package so the CLI can reuse them; this ``assert``
wrapper is test-only (``assert`` is stripped under ``python -O``).
"""

import uuid
from collections.abc import Collection

from sqlalchemy import Engine

from ledger.invariants import Snapshot, load_snapshot, problems


def assert_invariants(engine: Engine, payment_ids: Collection[uuid.UUID]) -> Snapshot:
    """Load a snapshot and fail with every violated invariant listed."""
    snap = load_snapshot(engine, payment_ids)
    found = problems(snap)
    assert not found, f"{len(found)} invariant violation(s):\n" + "\n".join(found[:25])
    return snap
