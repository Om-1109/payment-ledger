"""Prometheus metrics (Week 4 step 1, ADR 0006).

**What is measured**

- ``http_requests_total`` / ``http_request_duration_seconds``: every request
  except ``/metrics`` itself, by method, **route template** and status.
- ``ledger_error_responses_total{status,code}``: every error response, by its
  stable ``code`` (``concurrency_conflict``, ``rate_limited``, ...). The
  status label alone can't tell a lock timeout from an invalid transition;
  both are 409s.
- ``ledger_rate_limit_fail_open_total``: requests let through because Redis
  failed (ADR 0005). Not visible in any status code: they succeed.
- ``ledger_db_pool_*``: connection pool usage, read when Prometheus scrapes.

**Why route templates, not paths:** ``/v1/payments/<uuid>`` as a label would
create one time series per payment (unbounded memory in the app and in
Prometheus) and publish payment ids. ``/v1/payments/{payment_id}`` is one
series. Paths that match no route (scanners, typos) all share ``<unmatched>``,
so a flood of random URLs can't create series either.

**One registry per app**, not the global default: tests build many apps in
one process, and the global registry refuses a second metric with the same
name.

**Where error codes come from:** the error handlers (and idempotent replays
of stored errors) call ``record_error_code``, which puts the code on the
request's ``state``. The middleware reads it after the response. An exception
nothing handled is counted as 500 ``internal_error``.
"""

import time
from collections.abc import Iterable
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Histogram
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector
from sqlalchemy import Engine
from sqlalchemy.pool import QueuePool
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

METRICS_PATH = "/metrics"
UNMATCHED_ROUTE = "<unmatched>"
_ERROR_CODE_KEY = "ledger_error_code"

# Seconds. Dense between 5 ms and 1 s, where a healthy API lives; up to 10 s
# because a request can wait up to PAYMENT_LOCK_TIMEOUT_MS / IDEMPOTENCY_WAIT_MS
# (2 s each by default) before answering 409.
LATENCY_BUCKETS = (
    0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 10.0,
)  # fmt: skip


class PoolCollector(Collector):
    """Reads the SQLAlchemy pool at scrape time, so the numbers are current
    (a gauge set during requests would freeze at its last value when idle)."""

    def __init__(self) -> None:
        # Both set in the app's lifespan, where the engine is created.
        self.engine: Engine | None = None
        self.max_connections = 0  # pool_size + max_overflow, from settings

    def collect(self) -> Iterable[Metric]:
        pool = self.engine.pool if self.engine is not None else None
        if not isinstance(pool, QueuePool):
            return  # before startup, or a pool type without these counters
        in_use = GaugeMetricFamily(
            "ledger_db_pool_checked_out",
            "Connections currently held by requests.",
        )
        in_use.add_metric([], pool.checkedout())
        idle = GaugeMetricFamily("ledger_db_pool_idle", "Open connections waiting in the pool.")
        idle.add_metric([], pool.checkedin())
        limit = GaugeMetricFamily(
            "ledger_db_pool_max",
            "Most connections the pool will open (pool_size + max_overflow).",
        )
        limit.add_metric([], self.max_connections)
        yield from (in_use, idle, limit)


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        labels = ("method", "route", "status")
        self.requests = Counter(
            "http_requests", "HTTP requests handled.", labels, registry=self.registry
        )
        self.latency = Histogram(
            "http_request_duration_seconds",
            "Time from receiving the request to sending the last response byte.",
            labels,
            buckets=LATENCY_BUCKETS,
            registry=self.registry,
        )
        self.error_responses = Counter(
            "ledger_error_responses",
            "Error responses by HTTP status and stable error code.",
            ("status", "code"),
            registry=self.registry,
        )
        self.rate_limit_fail_open = Counter(
            "ledger_rate_limit_fail_open",
            "Requests allowed without a rate-limit check because Redis failed.",
            registry=self.registry,
        )
        self.pool = PoolCollector()
        self.registry.register(self.pool)


def record_error_code(request: Request, code: str) -> None:
    """Tell the metrics middleware which error code this response carries."""
    setattr(request.state, _ERROR_CODE_KEY, code)


def route_template(scope: Scope) -> str:
    route: Any = scope.get("route")  # set by Starlette's router when a route matches
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else UNMATCHED_ROUTE


class MetricsMiddleware:
    """Pure ASGI middleware (not ``BaseHTTPMiddleware``): no extra task per
    request, and the timing covers sending the whole response body."""

    def __init__(self, app: ASGIApp, metrics: Metrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == METRICS_PATH:
            await self.app(scope, receive, send)
            return

        # Request.state reads scope["state"]: make sure the handlers and we
        # share the same dict.
        state: dict[str, Any] = scope.setdefault("state", {})
        status = 500  # if the app raises before starting a response
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            # Unhandled: the outermost ServerErrorMiddleware turns it into a 500.
            status = 500
            state.setdefault(_ERROR_CODE_KEY, "internal_error")
            raise
        finally:
            elapsed = time.perf_counter() - start
            labels = (scope["method"], route_template(scope), str(status))
            self.metrics.requests.labels(*labels).inc()
            self.metrics.latency.labels(*labels).observe(elapsed)
            if status >= 400:
                code = state.get(_ERROR_CODE_KEY, "unknown")
                self.metrics.error_responses.labels(str(status), code).inc()
