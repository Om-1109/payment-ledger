"""The Hypothesis profiles are set up the way the property tests rely on."""

import pytest
from hypothesis import settings

from tests.hypothesis_profiles import CONCURRENT_OPS, DEFAULT_PROFILE, PROFILE_ENV, active_profile

PROFILES = ("ci", "dev", "thorough")


@pytest.mark.parametrize("name", PROFILES)
def test_every_profile_has_no_deadline(name: str) -> None:
    assert settings.get_profile(name).deadline is None


def test_profiles_get_stronger_from_ci_to_thorough() -> None:
    ci, dev, thorough = (settings.get_profile(n) for n in PROFILES)
    assert ci.max_examples < dev.max_examples < thorough.max_examples
    assert CONCURRENT_OPS["ci"] < CONCURRENT_OPS["dev"] < CONCURRENT_OPS["thorough"]


def test_thorough_runs_10000_operations_sequentially_and_concurrently() -> None:
    thorough = settings.get_profile("thorough")
    assert thorough.max_examples * thorough.stateful_step_count == 10_000
    assert CONCURRENT_OPS["thorough"] == 10_000


def test_every_profile_has_a_concurrent_op_count() -> None:
    assert set(CONCURRENT_OPS) == set(PROFILES)


def test_default_profile_is_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    assert active_profile() == DEFAULT_PROFILE == "ci"


def test_env_var_selects_the_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROFILE_ENV, "thorough")
    assert active_profile() == "thorough"
