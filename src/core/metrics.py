"""Prometheus metrics for the API, the in-process scheduler, and workers.

Label rule: label values must come from a small fixed set (method, route
template, status, outcome). Never IDs or raw URLs, because each unique label
combination is a separate time series kept forever.
"""

from __future__ import annotations

import time

import redis
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Gauge, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from src.core.config import settings
from src.core.logging_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------- API (RED)
HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests handled by the API.",
    ["method", "route", "status"],
)
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

# ---------------------------------------------------------------- Scheduler
SCHEDULER_PENDING_JOBS = Gauge(
    "orchestrator_scheduler_pending_jobs",
    "PENDING jobs seen in Postgres on the last scheduler tick.",
)
SCHEDULER_RUNNABLE_JOBS = Gauge(
    "orchestrator_scheduler_runnable_jobs",
    "PENDING jobs whose dependencies are met, on the last scheduler tick.",
)
SCHEDULER_ENQUEUED = Counter(
    "orchestrator_scheduler_enqueued_total",
    "Jobs the scheduler pushed onto the work stream.",
    ["decided_by"],  # heuristic | ai | ai_fallback
)
SCHEDULER_LOOP_ERRORS = Counter(
    "orchestrator_scheduler_loop_errors_total",
    "Unhandled errors in the scheduler loop.",
)

# ---------------------------------------------------------------- Worker
WORKER_JOBS = Counter(
    "orchestrator_worker_jobs_total",
    "Job executions finished by workers.",
    ["outcome"],  # completed | retry | failed | dlq
)
WORKER_JOB_DURATION = Histogram(
    "orchestrator_worker_job_duration_seconds",
    "Wall-clock time of one job execution.",
    ["outcome"],
    buckets=(0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600),
)
WORKER_JOBS_IN_PROGRESS = Gauge(
    "orchestrator_worker_jobs_in_progress",
    "Jobs currently executing in this worker.",
)
WORKER_LAST_LOOP = Gauge(
    "orchestrator_worker_last_loop_timestamp_seconds",
    "Unix time the worker loop last iterated. Alert if it stops moving.",
)
WORKER_RECLAIMED = Counter(
    "orchestrator_worker_reclaimed_messages_total",
    "Stale stream messages reclaimed from dead consumers (XAUTOCLAIM).",
)


class QueueCollector:
    """Reads queue depth from Redis at scrape time. Registered in the API only."""

    def __init__(self) -> None:
        self.client = redis.Redis(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            db=settings.REDIS_DB,
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )

    def describe(self):
        return []  # don't call collect() (and Redis) at registration time

    def collect(self):
        up = GaugeMetricFamily(
            "orchestrator_queue_metrics_up",
            "1 if queue metrics were read from Redis on this scrape, else 0.",
        )
        try:
            lag = pending = None
            for group in self.client.xinfo_groups(settings.JOB_STREAM_KEY):
                if group.get("name") == settings.JOB_STREAM_GROUP:
                    lag, pending = group.get("lag"), group.get("pending")
            dlq_length = self.client.xlen(settings.JOB_DLQ_STREAM_KEY)
        except redis.RedisError as exc:
            logger.debug("Queue metrics unavailable: %s", exc)
            up.add_metric([], 0)
            yield up
            return

        up.add_metric([], 1)
        yield up
        if lag is not None:
            yield GaugeMetricFamily(
                "orchestrator_queue_lag",
                "Stream entries not yet delivered to any worker (waiting work).",
                value=lag,
            )
        if pending is not None:
            yield GaugeMetricFamily(
                "orchestrator_queue_pending",
                "Entries delivered to a worker but not yet ACKed (in-flight work).",
                value=pending,
            )
        yield GaugeMetricFamily(
            "orchestrator_dlq_length",
            "Entries in the dead-letter stream.",
            value=dlq_length,
        )


_queue_collector: QueueCollector | None = None


def register_queue_collector() -> None:
    """Safe to call more than once."""
    global _queue_collector
    if _queue_collector is None:
        _queue_collector = QueueCollector()
        REGISTRY.register(_queue_collector)


def metrics_response() -> Response:
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


def route_template(request: Request) -> str:
    """Matched route template incl. router prefix, e.g. /api/v1/jobs/{job_id}."""
    route = request.scope.get("route")
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    if not template:
        return "unmatched"  # 404s and scanners share one label value
    path = request.scope.get("path", "")
    try:
        rendered = template.format(**{k: str(v) for k, v in request.path_params.items()})
    except (KeyError, IndexError, ValueError):
        return template
    if rendered and path.endswith(rendered):
        return path[: len(path) - len(rendered)] + template
    return template


class MetricsMiddleware(BaseHTTPMiddleware):
    """Count requests and time them, labelled by route template."""

    async def dispatch(self, request: Request, call_next) -> Response:
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            route_label = route_template(request)
            HTTP_REQUESTS.labels(request.method, route_label, str(status_code)).inc()
            HTTP_REQUEST_DURATION.labels(request.method, route_label).observe(
                time.perf_counter() - start
            )