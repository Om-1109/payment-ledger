"""Fixtures and setup shared by unit and integration tests."""

# Imported for its side effect: registers and loads the Hypothesis profile
# before any test module runs.
import tests.hypothesis_profiles  # noqa: F401
