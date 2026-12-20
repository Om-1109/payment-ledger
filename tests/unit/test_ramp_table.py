"""loadtest/ramp_table.py: per-level numbers and the capacity rule, on hand-made
summaries shaped like k6's --summary-export (keys copied from a real ramp run)."""

import json
from pathlib import Path
from typing import Any

import pytest

from loadtest import ramp_table
from loadtest.ramp_table import Level, capacity, levels

HOLD_S = 10.0


def level_metrics(
    level: int, completed: int, p95: float, ok: int = 0, r429: int = 0
) -> dict[str, Any]:
    return {
        f"mix_iterations{{level:{level}}}": {"count": completed, "rate": 1.0},
        f"ledger_responses{{level:{level},outcome:2xx}}": {"count": ok, "rate": 1.0},
        f"ledger_responses{{level:{level},outcome:429}}": {"count": r429, "rate": 0.0},
        f"ledger_responses{{level:{level},outcome:5xx}}": {"count": 0, "rate": 0.0},
        f"http_req_duration{{level:{level}}}": {
            "med": p95 / 2, "p(95)": p95, "p(99)": p95 * 1.5, "avg": p95 / 2,
        },
    }  # fmt: skip


def summary(*parts: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, Any] = {"http_req_duration": {"med": 1.0}, "mix_iterations": {"count": 1}}
    for part in parts:
        metrics |= part
    return {"metrics": metrics}


def test_levels_are_read_sorted_by_rate_not_by_text() -> None:
    rows = levels(summary(level_metrics(10, 100, 20, ok=310), level_metrics(5, 50, 15)), HOLD_S)
    assert [r.offered_its for r in rows] == [5, 10]  # "10" < "5" as text
    ten = rows[1]
    assert (ten.completed, ten.ok_2xx, ten.p95_ms, ten.p99_ms) == (100, 310, 20, 30)
    assert ten.completed_share == 1.0


def test_untagged_and_ramp_metrics_are_not_levels() -> None:
    s = summary(level_metrics(5, 50, 15))
    s["metrics"]["mix_iterations{level:ramp}"] = {"count": 7}
    assert [r.offered_its for r in levels(s, HOLD_S)] == [5]


def row(rate: float, share: float, p95: float) -> Level:
    return Level(rate, round(rate * HOLD_S * share), HOLD_S, 0, 0, 0, p95 / 2, p95, p95)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([row(10, 1.0, 20), row(20, 0.99, 120), row(30, 0.80, 2000)], 20),
        ([row(10, 1.0, 20), row(20, 1.0, 600)], 10),  # p95 over 500 ms fails
        ([row(10, 1.0, 20), row(20, 0.94, 100)], 10),  # under 95% done fails
        ([row(10, 1.0, 20), row(20, 0.5, 900), row(30, 1.0, 50)], 10),  # no pass after a fail
        ([row(10, 0.5, 900)], None),
        ([row(10, 1.0, 499.9), row(20, 0.95, 20)], 20),  # bounds: 95% passes, 500 ms fails
    ],
)
def test_capacity_rule(rows: list[Level], expected: float | None) -> None:
    assert capacity(rows) == expected


def test_main_prints_the_table_and_capacity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "ramp.json"
    path.write_text(json.dumps(summary(level_metrics(5, 50, 15), level_metrics(10, 60, 900))))
    assert ramp_table.main([str(path), "--hold-s", str(HOLD_S)]) == 0
    out = capsys.readouterr().out
    assert "capacity: 5 it/s" in out
    verdicts = [line.rsplit(maxsplit=1)[-1] for line in out.splitlines()[1:3]]
    assert verdicts == ["pass", "fail"]


def test_main_refuses_a_summary_without_levels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "mix.json"
    path.write_text(json.dumps(summary()))
    assert ramp_table.main([str(path)]) == 1
    assert "no ramp levels" in capsys.readouterr().err


@pytest.mark.parametrize("hold", ["0", "-5", "x"])
def test_bad_hold_exits_2(hold: str, tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        ramp_table.main([str(tmp_path / "x.json"), "--hold-s", hold])
    assert exc.value.code == 2
