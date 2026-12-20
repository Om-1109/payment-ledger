"""Turn a ramp run's k6 summary into a per-level table and read capacity off it.

    uv run python -m loadtest.ramp_table docs/benchmarks/raw/ramp.json --hold-s 30

Input: the ``--summary-export`` JSON of ``mix.js`` run with ``EXECUTOR=ramp``.
Every metric of an iteration is tagged ``level`` (the offered iterations/s
held when it started), so the summary has, per level:
``mix_iterations{level:L}`` (completed), ``ledger_responses{level:L,outcome:...}``
and ``http_req_duration{level:L}``.

**Capacity rule** (stated in docs/benchmarks.md): the highest level that
completed at least 95% of the iterations offered (``L * hold_s``) with
p95 latency under 500 ms, *and* every lower level passed too. A level that
passes after one that failed is noise from a queue draining, not capacity.
The rule is fixed in code so the number isn't picked by eye after seeing the
results; read the table anyway.

Exit codes: 0 ok, 1 the file has no ramp levels, 2 bad arguments.
"""

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MIN_COMPLETED = 0.95
MAX_P95_MS = 500.0
_LEVEL = re.compile(r"^mix_iterations\{level:(\d+(?:\.\d+)?)\}$")


@dataclass(frozen=True, slots=True)
class Level:
    offered_its: float  # iterations/s offered (the level)
    completed: int  # iterations started at this level that finished
    hold_s: float
    ok_2xx: int
    rate_limited: int  # 429
    server_errors: int  # 5xx
    p50_ms: float
    p95_ms: float
    p99_ms: float

    @property
    def completed_share(self) -> float:
        return self.completed / (self.offered_its * self.hold_s)

    @property
    def passes(self) -> bool:
        return self.completed_share >= MIN_COMPLETED and self.p95_ms < MAX_P95_MS


def _count(metrics: Mapping[str, Any], key: str) -> int:
    return int(metrics.get(key, {}).get("count", 0))


def levels(summary: Mapping[str, Any], hold_s: float) -> list[Level]:
    metrics: Mapping[str, Any] = summary["metrics"]
    found = sorted(float(m[1]) for k in metrics if (m := _LEVEL.match(k)))
    out = []
    for value in found:
        tag = f"{value:g}"
        latency = metrics.get(f"http_req_duration{{level:{tag}}}", {})
        out.append(
            Level(
                offered_its=value,
                completed=_count(metrics, f"mix_iterations{{level:{tag}}}"),
                hold_s=hold_s,
                ok_2xx=_count(metrics, f"ledger_responses{{level:{tag},outcome:2xx}}"),
                rate_limited=_count(metrics, f"ledger_responses{{level:{tag},outcome:429}}"),
                server_errors=_count(metrics, f"ledger_responses{{level:{tag},outcome:5xx}}"),
                p50_ms=float(latency.get("med", 0.0)),
                p95_ms=float(latency.get("p(95)", 0.0)),
                p99_ms=float(latency.get("p(99)", 0.0)),
            )
        )
    return out


def capacity(rows: Sequence[Level]) -> float | None:
    """The highest level of the unbroken run of passing levels from the bottom."""
    best = None
    for row in rows:  # sorted by offered rate
        if not row.passes:
            break
        best = row.offered_its
    return best


def table(rows: Sequence[Level]) -> str:
    """Counts, not rates: an iteration is tagged with the level it *started*
    in, and at an overloaded level many finish later (during the next level or
    k6's graceful stop), so ``done / hold_s`` would overstate throughput.
    Throughput comes from the fixed-rate runs (k6's wall-clock ``http_reqs``)."""
    head = (
        f"{'it/s':>6} {'offered':>8} {'done':>6} {'done %':>6} {'2xx':>6} {'429':>5} "
        f"{'5xx':>5} {'p50 ms':>8} {'p95 ms':>8} {'p99 ms':>8}  rule"
    )
    lines = [head]
    for r in rows:
        lines.append(
            f"{r.offered_its:>6g} {r.offered_its * r.hold_s:>8.0f} {r.completed:>6} "
            f"{100 * r.completed_share:>5.0f}% {r.ok_2xx:>6} {r.rate_limited:>5} "
            f"{r.server_errors:>5} {r.p50_ms:>8.0f} {r.p95_ms:>8.0f} {r.p99_ms:>8.0f}  "
            f"{'pass' if r.passes else 'fail'}"
        )
    return "\n".join(lines)


def _positive(value: str) -> float:
    n = float(value)
    if not n > 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return n


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m loadtest.ramp_table", description=__doc__)
    parser.add_argument("summary", type=Path, help="k6 --summary-export JSON of a ramp run")
    parser.add_argument("--hold-s", type=_positive, default=30.0, help="HOLD_S of the run")
    args = parser.parse_args(argv)

    rows = levels(json.loads(args.summary.read_text()), args.hold_s)
    if not rows:
        print(f"error: no ramp levels in {args.summary} (was EXECUTOR=ramp?)", file=sys.stderr)
        return 1
    print(table(rows))
    cap = capacity(rows)
    rule = f">= {MIN_COMPLETED:.0%} of offered completed and p95 < {MAX_P95_MS:g} ms"
    if cap is None:
        print(f"capacity: below the lowest level (no level passed: {rule})")
    else:
        print(f"capacity: {cap:g} it/s (highest level passing {rule}, all lower ones too)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
