"""Hypothesis profiles: how hard the property tests search.

Pick one with ``HYPOTHESIS_PROFILE=<name>`` (or pytest's
``--hypothesis-profile=<name>``). The default is ``ci``, so a plain
``uv run pytest`` stays fast.

- ``ci``: a quick smoke run on every push (a few hundred API calls).
- ``dev``: a deeper local run while working on the payment rules.
- ``thorough``: the recorded run: about 10,000 operations sequentially
  (200 examples x 50 steps) and 10,000 in the concurrent test.

Every profile sets ``deadline=None``. Hypothesis fails an example that takes
longer than its deadline (200 ms by default), and a round trip through the API
to a real Postgres can take longer than that for reasons unrelated to our code
(a slow COMMIT, a GC pause, Docker on WSL2). A deadline would make the tests
flaky, not stricter.
"""

import os

from hypothesis import settings

PROFILE_ENV = "HYPOTHESIS_PROFILE"
DEFAULT_PROFILE = "ci"

# Total operations for the concurrent property test (step 3). Hypothesis
# profiles can only hold Hypothesis's own settings, so this lives next to them.
CONCURRENT_OPS: dict[str, int] = {"ci": 300, "dev": 2_000, "thorough": 10_000}

settings.register_profile(
    "ci", max_examples=10, stateful_step_count=20, deadline=None, print_blob=True
)
settings.register_profile(
    "dev", max_examples=50, stateful_step_count=50, deadline=None, print_blob=True
)
settings.register_profile(
    "thorough", max_examples=200, stateful_step_count=50, deadline=None, print_blob=True
)


def active_profile() -> str:
    return os.environ.get(PROFILE_ENV, DEFAULT_PROFILE)


def concurrent_ops() -> int:
    """Operation count for the concurrent test under the active profile."""
    return CONCURRENT_OPS[active_profile()]


settings.load_profile(active_profile())
