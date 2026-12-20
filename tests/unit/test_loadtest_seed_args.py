"""loadtest/seed.py argument checks: rejected before any database access."""

from pathlib import Path

import pytest

from loadtest import seed


@pytest.mark.parametrize(
    "argv", [["--merchants", "0"], ["--customers", "x"], ["--merchants", "10001"]]
)
def test_bad_arguments_exit_2(argv: list[str], tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        seed.main([*argv, "--out", str(tmp_path / "k.json")])
    assert exc.value.code == 2
    assert not (tmp_path / "k.json").exists()
