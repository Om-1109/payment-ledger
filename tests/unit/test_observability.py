"""The Grafana dashboard and Prometheus config must match the app's metrics.

A renamed metric would otherwise only show up as an empty panel. This needs
no Docker: it parses the files in observability/ and compares them with what
`Metrics()` registers.
"""

import json
import re
from pathlib import Path
from typing import Any

from prometheus_client.core import Metric
from sqlalchemy import create_engine

from ledger.metrics import Metrics

ROOT = Path(__file__).resolve().parents[2]
OBS = ROOT / "observability"
DASHBOARD = OBS / "grafana" / "dashboards" / "ledger.json"

# `name{` in PromQL: every query in the dashboard uses a label selector.
METRIC_IN_EXPR = re.compile(r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\{")
SUFFIXES = {"counter": ("_total",), "histogram": ("_bucket", "_sum", "_count"), "gauge": ("",)}


def exposed_names() -> set[str]:
    """Series names a scrape of a running app can contain."""
    metrics = Metrics()
    # No connection is made: the pool collector only reads QueuePool counters.
    metrics.pool.engine = create_engine("postgresql+psycopg://u:p@localhost:1/db")
    families: list[Metric] = list(metrics.registry.collect())
    return {f.name + suffix for f in families for suffix in SUFFIXES.get(f.type, ("",))}


def dashboard() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(DASHBOARD.read_text())
    return data


def exprs() -> list[str]:
    return [t["expr"] for p in dashboard()["panels"] for t in p["targets"]]


def test_every_dashboard_metric_exists_in_the_app() -> None:
    used = {name for e in exprs() for name in METRIC_IN_EXPR.findall(e)}
    assert used, "no metric names found: did the query style change?"
    assert used - exposed_names() == set()


def test_every_query_targets_the_scrape_job() -> None:
    job = re.search(r"job_name:\s*(\S+)", (OBS / "prometheus.yml").read_text())
    assert job is not None
    for e in exprs():
        selectors = re.findall(r"\{([^}]*)\}", e)
        assert selectors
        assert all(f'job="{job.group(1)}"' in s for s in selectors), e


def test_panels_use_the_provisioned_datasource() -> None:
    ds = (OBS / "grafana" / "provisioning" / "datasources" / "prometheus.yml").read_text()
    uid = re.search(r"uid:\s*(\S+)", ds)
    assert uid is not None
    for panel in dashboard()["panels"]:
        assert panel["datasource"]["uid"] == uid.group(1), panel["title"]
