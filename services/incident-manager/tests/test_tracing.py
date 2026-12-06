"""Tests for OpenTelemetry tracing: request spans, custom spans and SQL spans."""

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from app import tracing
from app.config import Settings

VALID = {"title": "Payments returning 5xx", "service": "payments", "severity": "sev2"}


def server_spans(exporter):
    return [s for s in exporter.get_finished_spans() if s.kind == SpanKind.SERVER]


def test_request_creates_a_server_span_with_route(client, span_exporter):
    client.get("/incidents")

    [span] = server_spans(span_exporter)
    assert span.attributes["http.route"] == "/incidents"


def test_probe_and_metrics_requests_are_not_traced(client, span_exporter):
    client.get("/health")
    client.get("/metrics")

    assert server_spans(span_exporter) == []


def test_custom_span_is_a_child_of_the_request_span(client, span_exporter):
    client.post("/incidents", json=VALID)

    spans = {s.name: s for s in span_exporter.get_finished_spans()}
    custom = spans["incidents.create"]
    [request] = server_spans(span_exporter)
    assert custom.parent.span_id == request.context.span_id
    assert custom.attributes["incident.service"] == "payments"
    assert custom.attributes["incident.severity"] == "sev2"
    assert custom.attributes["incident.id"]


def test_sql_queries_appear_as_spans_inside_the_request(client, span_exporter):
    client.post("/incidents", json=VALID)

    [request] = server_spans(span_exporter)
    sql_spans = [s for s in span_exporter.get_finished_spans() if s.kind == SpanKind.CLIENT
                 and s.attributes.get("db.system") == "postgresql"]
    assert sql_spans, "expected one span per SQL statement"
    assert all(s.context.trace_id == request.context.trace_id for s in sql_spans)
    assert any(s.attributes.get("db.statement", "").startswith("INSERT INTO incidents") for s in sql_spans)


def test_configure_tracing_sets_provider_with_service_identity(monkeypatch):
    providers = []
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", providers.append)
    monkeypatch.setattr(tracing, "OTLPSpanExporter", InMemorySpanExporter)

    enabled = tracing.configure_tracing(Settings(tracing_enabled=True, database_password="x", webhook_token="w" * 16))

    assert enabled is True
    [provider] = providers
    assert provider.resource.attributes["service.name"] == "incident-manager"
    provider.shutdown()
