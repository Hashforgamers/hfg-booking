"""Latency percentiles, structured logs and optional tracing for a Flask backend.

Self-contained and copied into each backend (like demo_mode.py). Nothing here can
change a response, and every part degrades to "off" when it cannot start.

* Latency: every LATENCY_SUMMARY_SECONDS (default 300, 0 turns it off) each worker
  prints one ``latency_summary`` JSON line with the count, p50, p95, p99 and 5xx
  count of its slowest routes.
* LOG_FORMAT=json prints every log record as one JSON object with the request id.
  Any other value keeps the existing text format.
* Tracing starts only when OTEL_EXPORTER_OTLP_ENDPOINT is set. The other standard
  OTEL_* variables (OTEL_EXPORTER_OTLP_HEADERS, OTEL_TRACES_SAMPLER, ...) apply.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone

from flask import g, has_request_context, request

SAMPLES_PER_ROUTE = 500
ROUTES_IN_SUMMARY = 15


def _summary_seconds() -> int:
    try:
        return max(0, int(os.getenv("LATENCY_SUMMARY_SECONDS") or 300))
    except ValueError:
        return 300


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if has_request_context():
            entry["request_id"] = getattr(g, "request_id", None)
            entry["method"] = request.method
            entry["path"] = request.path
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str, ensure_ascii=False)


def percentile(ordered, fraction: float) -> float:
    """Nearest-rank percentile of an already sorted, non-empty list."""
    rank = max(1, -(-len(ordered) * fraction // 1))
    return ordered[min(len(ordered), int(rank)) - 1]


class LatencyRecorder:
    """Newest request times per route, summarised at most once per interval."""

    def __init__(self, interval: int, clock=time.monotonic):
        self.interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._reset(clock())

    def _reset(self, now: float) -> None:
        self._since = now
        self._times: dict = {}
        self._counts: dict = {}
        self._errors: dict = {}

    def record(self, route: str, elapsed_ms: float, status: int):
        """Store one request. Returns the finished summary when the interval is over."""
        with self._lock:
            self._times.setdefault(route, deque(maxlen=SAMPLES_PER_ROUTE)).append(elapsed_ms)
            self._counts[route] = self._counts.get(route, 0) + 1
            if status >= 500:
                self._errors[route] = self._errors.get(route, 0) + 1
            now = self._clock()
            if now - self._since < self.interval:
                return None
            window, times, counts, errors = now - self._since, self._times, self._counts, self._errors
            self._reset(now)
        rows = []
        for name, values in times.items():
            ordered = sorted(values)
            rows.append({
                "route": name, "count": counts[name], "errors_5xx": errors.get(name, 0),
                "p50_ms": round(percentile(ordered, 0.50), 1),
                "p95_ms": round(percentile(ordered, 0.95), 1),
                "p99_ms": round(percentile(ordered, 0.99), 1),
            })
        rows.sort(key=lambda row: row["p95_ms"], reverse=True)
        return {"window_seconds": round(window), "requests": sum(counts.values()), "routes": rows[:ROUTES_IN_SUMMARY]}


def _latency_logger() -> logging.Logger:
    # Its own handler: some backends run the root logger at WARNING.
    logger = logging.getLogger("hfg.latency")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def _install_latency(app, service: str) -> None:
    interval = _summary_seconds()
    if not interval:
        return
    recorder = LatencyRecorder(interval)
    logger = _latency_logger()

    def start_clock():
        g._latency_started = time.perf_counter()

    @app.after_request
    def record_latency(response):
        try:
            started = getattr(g, "_latency_started", None)
            if started is not None and request.method != "OPTIONS":
                # The route pattern, never the raw path: ids would make every URL its own row.
                rule = request.url_rule.rule if request.url_rule else "(no route)"
                summary = recorder.record(f"{request.method} {rule}", (time.perf_counter() - started) * 1000, response.status_code)
                if summary:
                    logger.info(json.dumps({"event": "latency_summary", "service": service, "pid": os.getpid(), **summary}))
        except Exception:
            app.logger.debug("latency recording failed", exc_info=True)
        return response

    app.before_request_funcs.setdefault(None, []).insert(0, start_clock)


def _install_json_logs(service: str) -> None:
    if (os.getenv("LOG_FORMAT") or "").strip().lower() != "json":
        return
    formatter = JsonFormatter(service)
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    for handler in root.handlers:
        handler.setFormatter(formatter)


def _install_tracing(app, service: str, db=None) -> bool:
    if not (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
        return False
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.flask import FlaskInstrumentor
        from opentelemetry.instrumentation.requests import RequestsInstrumentor
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        name = os.getenv("OTEL_SERVICE_NAME") or service
        provider = TracerProvider(resource=Resource.create({"service.name": name}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)
        FlaskInstrumentor().instrument_app(app, excluded_urls="health,socket.io")
        RequestsInstrumentor().instrument()
        if db is not None:
            with app.app_context():
                SQLAlchemyInstrumentor().instrument(engine=db.engine)
        return True
    except Exception:
        app.logger.warning("Tracing could not start; continuing without it", exc_info=True)
        return False


def install_observability(app, service: str, db=None) -> None:
    """Call once, at the end of create_app()."""
    _install_json_logs(service)
    _install_latency(app, service)
    _install_tracing(app, service, db)
