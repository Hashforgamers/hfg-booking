"""Latency summary, JSON logs and the tracing switch (shared observability module)."""
import importlib
import json
import logging

import pytest
from flask import Flask


def _module():
    for name in ("utils.observability", "services.observability", "app.services.observability"):
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError:
            continue
    raise ImportError("observability")


obs = _module()


def test_percentiles_use_nearest_rank():
    values = list(range(1, 101))
    assert [obs.percentile(values, f) for f in (0.5, 0.95, 0.99)] == [50, 95, 99]
    assert obs.percentile([7], 0.95) == 7


def test_summary_is_per_route_slowest_first_and_starts_over():
    now = [0.0]
    recorder = obs.LatencyRecorder(300, clock=lambda: now[0])
    for ms in range(1, 21):
        assert recorder.record("GET /fast", ms, 200) is None
    assert recorder.record("GET /slow/<int:id>", 900, 500) is None
    now[0] = 301
    summary = recorder.record("GET /fast", 5, 200)
    assert [row["route"] for row in summary["routes"]] == ["GET /slow/<int:id>", "GET /fast"]
    assert summary["routes"][0]["errors_5xx"] == 1 and summary["requests"] == 22
    assert summary["routes"][1]["p95_ms"] == 19
    assert recorder.record("GET /fast", 5, 200) is None


def _app(**config):
    app = Flask("obs")

    @app.get("/items/<int:item>")
    def item(item):
        return {"item": item}

    obs.install_observability(app, "test-service")
    return app


def test_responses_do_not_change_and_ids_are_grouped(monkeypatch):
    monkeypatch.setenv("LATENCY_SUMMARY_SECONDS", "300")
    seen = []
    monkeypatch.setattr(obs.LatencyRecorder, "record", lambda self, route, ms, status: seen.append((route, status)))
    client = _app().test_client()
    assert client.get("/items/1").get_json() == {"item": 1}
    client.get("/items/2")
    client.get("/missing")
    assert seen == [("GET /items/<int:item>", 200)] * 2 + [("GET (no route)", 404)]


def test_a_broken_recorder_never_breaks_a_request(monkeypatch):
    def boom(*_):
        raise RuntimeError("boom")
    monkeypatch.setattr(obs.LatencyRecorder, "record", boom)
    assert _app().test_client().get("/items/1").status_code == 200


def test_json_formatter_keeps_message_and_traceback():
    try:
        raise ValueError("bad")
    except ValueError:
        import sys
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed %s", ("job",), sys.exc_info())
    entry = json.loads(obs.JsonFormatter("svc").format(record))
    assert entry["message"] == "failed job" and entry["service"] == "svc" and "ValueError: bad" in entry["exception"]


def test_text_logs_stay_unless_json_is_asked_for(monkeypatch):
    handler = logging.StreamHandler()
    before = handler.formatter
    monkeypatch.setattr(logging.getLogger(), "handlers", [handler])
    monkeypatch.delenv("LOG_FORMAT", raising=False)
    obs._install_json_logs("svc")
    assert handler.formatter is before
    monkeypatch.setenv("LOG_FORMAT", "json")
    obs._install_json_logs("svc")
    assert isinstance(handler.formatter, obs.JsonFormatter)


def test_tracing_is_off_without_an_endpoint(monkeypatch):
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    assert obs._install_tracing(Flask("off"), "svc") is False


def test_tracing_records_a_request_when_enabled(monkeypatch):
    pytest.importorskip("opentelemetry.instrumentation.flask")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    from opentelemetry.sdk.trace import export
    names = []

    class Capture:
        def __init__(self, *_): pass
        def on_start(self, span, parent_context=None): pass
        def _on_ending(self, span): pass
        def on_end(self, span): names.append(span.name)
        def shutdown(self): pass
        def force_flush(self, timeout_millis=0): return True

    monkeypatch.setattr(export, "BatchSpanProcessor", Capture)
    app = Flask("traced")
    app.add_url_rule("/ping", view_func=lambda: "ok")
    assert obs._install_tracing(app, "svc") is True
    assert app.test_client().get("/ping").data == b"ok"
    assert any("/ping" in name for name in names)
