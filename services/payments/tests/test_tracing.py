"""Tests for OpenTelemetry tracing: request spans, custom spans and log correlation."""

import io
import json
import logging

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from app import tracing
from app.config import Settings
from app.logging_config import JsonFormatter

VALID_PAYMENT = {"order_id": "ord-001", "amount": "49.99", "currency": "USD"}


def server_spans(exporter):
    return [s for s in exporter.get_finished_spans() if s.kind == SpanKind.SERVER]


def test_request_creates_a_server_span_with_route(client, span_exporter):
    client.get("/payments")

    [span] = server_spans(span_exporter)
    assert span.attributes["http.route"] == "/payments"
    assert "GET" in span.name


def test_failed_request_span_records_status_code(client, span_exporter):
    client.get("/payments/does-not-exist")

    [span] = server_spans(span_exporter)
    assert span.attributes["http.route"] == "/payments/{payment_id}"
    status_attr = span.attributes.get("http.response.status_code", span.attributes.get("http.status_code"))
    assert status_attr == 404


def test_probe_and_metrics_requests_are_not_traced(client, span_exporter):
    for path in ("/health", "/ready", "/metrics"):
        client.get(path)

    assert span_exporter.get_finished_spans() == ()


def test_custom_span_is_a_child_of_the_request_span(client, span_exporter):
    client.post("/payments", json=VALID_PAYMENT)

    spans = {s.name: s for s in span_exporter.get_finished_spans()}
    custom = spans["payments.process"]
    [request] = server_spans(span_exporter)
    assert custom.parent.span_id == request.context.span_id
    assert custom.context.trace_id == request.context.trace_id
    assert custom.attributes["payment.amount"] == "49.99"
    assert custom.attributes["payment.currency"] == "USD"
    assert custom.attributes["payment.order_id"] == "ord-001"
    assert custom.attributes["payment.id"]


def test_invalid_request_has_no_custom_span(client, span_exporter):
    client.post("/payments", json={**VALID_PAYMENT, "amount": "-1"})

    assert "payments.process" not in {s.name for s in span_exporter.get_finished_spans()}


def test_log_lines_inside_a_request_carry_the_trace_id(client, span_exporter):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("payments"))
    access_logger = logging.getLogger("app.access")
    access_logger.addHandler(handler)
    try:
        client.get("/payments")
    finally:
        access_logger.removeHandler(handler)

    entry = json.loads(stream.getvalue().strip().splitlines()[-1])
    [span] = server_spans(span_exporter)
    assert entry["trace_id"] == format(span.context.trace_id, "032x")
    assert len(entry["span_id"]) == 16


def test_log_lines_outside_a_request_have_no_trace_id(span_exporter):
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "startup", None, None)

    entry = json.loads(JsonFormatter("payments").format(record))

    assert "trace_id" not in entry


# ---------- configure_tracing ----------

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
    assert attributes["service.name"] == "payments"
    assert attributes["service.version"] == "9.9.9"
    assert attributes["service.namespace"] == "incidentlens"
    provider.shutdown()
