"""Unit tests for turning a DB SUM result into exact integer paise."""

from decimal import Decimal

import pytest

from ledger.services.balance import to_paise


def test_no_entries_means_zero() -> None:
    assert to_paise(None) == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, 0),
        (129999, 129999),
        (-50000, -50000),
        (Decimal("129999"), 129999),
        (Decimal("-50000"), -50000),
        (Decimal("100.000"), 100),  # NUMERIC may carry a zero scale
        # Bigger than any float can represent exactly (2**53 + 1): must stay exact.
        (Decimal("9007199254740993"), 9007199254740993),
    ],
)
def test_converts_exactly(raw: Decimal | int, expected: int) -> None:
    result = to_paise(raw)
    assert result == expected
    assert type(result) is int


def test_rejects_fractional_paise() -> None:
    with pytest.raises(ValueError, match="whole number"):
        to_paise(Decimal("10.5"))


@pytest.mark.parametrize("bad", [10.0, True, "100"])
def test_rejects_non_integer_types(bad: object) -> None:
    with pytest.raises(TypeError):
        to_paise(bad)  # type: ignore[arg-type]  # deliberately wrong type
