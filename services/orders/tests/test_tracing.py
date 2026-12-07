"""Tests for OpenTelemetry tracing: request spans, custom spans and log correlation."""

import io
import json
import logging

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from app import tracing
from app.config import Settings
from app.logging_config import JsonFormatter

VALID_ORDER = {"customer_id": "cust-001", "item_id": "item-001", "quantity": 2}


def server_spans(exporter):
    return [s for s in exporter.get_finished_spans() if s.kind == SpanKind.SERVER]


def test_request_creates_a_server_span_with_route(client, span_exporter):
    client.get("/orders")

    [span] = server_spans(span_exporter)
    assert span.attributes["http.route"] == "/orders"
    assert "GET" in span.name


def test_failed_request_span_records_status_code(client, span_exporter):
    client.get("/orders/does-not-exist")

    [span] = server_spans(span_exporter)
    assert span.attributes["http.route"] == "/orders/{order_id}"
    status_attr = span.attributes.get("http.response.status_code", span.attributes.get("http.status_code"))
    assert status_attr == 404


def test_probe_and_metrics_requests_are_not_traced(client, span_exporter):
    for path in ("/health", "/ready", "/metrics"):
        client.get(path)

    assert span_exporter.get_finished_spans() == ()


def test_custom_span_is_a_child_of_the_request_span(client, span_exporter):
    client.post("/orders", json=VALID_ORDER)

    spans = {s.name: s for s in span_exporter.get_finished_spans()}
    custom = spans["orders.create"]
    [request] = server_spans(span_exporter)
    assert custom.parent.span_id == request.context.span_id
    assert custom.context.trace_id == request.context.trace_id
    assert custom.attributes["order.quantity"] == 2
    assert custom.attributes["order.item_id"] == "item-001"
    assert custom.attributes["order.id"]


def test_invalid_request_has_no_custom_span(client, span_exporter):
    client.post("/orders", json={**VALID_ORDER, "quantity": 0})

    assert "orders.create" not in {s.name for s in span_exporter.get_finished_spans()}


def test_log_lines_inside_a_request_carry_the_trace_id(client, span_exporter):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("orders"))
    access_logger = logging.getLogger("app.access")
    access_logger.addHandler(handler)
    try:
        client.get("/orders")
    finally:
        access_logger.removeHandler(handler)

    entry = json.loads(stream.getvalue().strip().splitlines()[-1])
    [span] = server_spans(span_exporter)
    assert entry["trace_id"] == format(span.context.trace_id, "032x")
    assert len(entry["span_id"]) == 16


def test_log_lines_outside_a_request_have_no_trace_id(span_exporter):
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "startup", None, None)

    entry = json.loads(JsonFormatter("orders").format(record))

    assert "trace_id" not in entry


# ---------- configure_tracing ----------

def test_sql_queries_appear_as_spans_inside_the_request(client, span_exporter):
    client.post("/orders", json={"customer_id": "c", "item_id": "i", "quantity": 1})

    [request] = server_spans(span_exporter)
    sql_spans = [s for s in span_exporter.get_finished_spans() if s.kind == SpanKind.CLIENT
                 and s.attributes.get("db.system") == "postgresql"]
    assert sql_spans, "expected one span per SQL statement"
    assert all(s.context.trace_id == request.context.trace_id for s in sql_spans)
    assert any(s.attributes.get("db.statement", "").startswith("INSERT INTO orders") for s in sql_spans)


def test_configure_tracing_does_nothing_when_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", calls.append)

    assert tracing.configure_tracing(Settings(tracing_enabled=False)) is False
    assert calls == []


def test_configure_tracing_sets_provider_with_service_identity(monkeypatch):
    providers = []
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", providers.append)
    # Don't try to reach a real collector during tests.
    monkeypatch.setattr(tracing, "OTLPSpanExporter", InMemorySpanExporter)

    enabled = tracing.configure_tracing(Settings(tracing_enabled=True, service_version="9.9.9"))

    assert enabled is True
    [provider] = providers
    attributes = provider.resource.attributes
    assert attributes["service.name"] == "orders"
    assert attributes["service.version"] == "9.9.9"
    assert attributes["service.namespace"] == "incidentlens"
    provider.shutdown()
