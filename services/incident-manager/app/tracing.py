"""OpenTelemetry tracing.

A *trace* follows one request; it is made of *spans* (timed steps). This module:
1. instrument_app(): makes FastAPI create one span per request automatically.
2. configure_tracing(): when TRACING_ENABLED=true, sends finished spans over OTLP
   to the address in OTEL_EXPORTER_OTLP_ENDPOINT (in Kubernetes: Alloy, which
   forwards them to Tempo).

When tracing is disabled (the default on your PC), spans are created as cheap
"no-op" spans and nothing is sent anywhere.

Custom spans in business code:
    tracer = trace.get_tracer(__name__)
    with tracer.start_as_current_span("incidents.create") as span:
        span.set_attribute("incident.severity", "sev2")
"""

import logging

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app.config import Settings

# Probe and scrape requests are not traced (same reason they are not logged or counted).
EXCLUDED_URLS = "/health,/ready,/metrics"

logger = logging.getLogger(__name__)


def instrument_app(app: FastAPI) -> None:
    """Create a span for every HTTP request handled by the app."""
    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls=EXCLUDED_URLS,
        # Skip the tiny internal "http receive" / "http send" spans: they add noise, not insight.
        exclude_spans=["receive", "send"],
    )


def configure_tracing(settings: Settings) -> bool:
    """Start exporting spans if tracing is enabled. Returns True when enabled."""
    if not settings.tracing_enabled:
        logger.info("Tracing disabled (TRACING_ENABLED=false)")
        return False

    # The resource describes *who* produced the spans; Tempo groups traces by service.name.
    resource = Resource.create({
        "service.name": settings.service_name,
        "service.version": settings.service_version,
        "service.namespace": "incidentlens",
    })
    provider = TracerProvider(resource=resource)
    # Batch spans in memory and send them in the background, so requests never wait.
    # OTLPSpanExporter reads the destination from OTEL_EXPORTER_OTLP_ENDPOINT.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    logger.info("Tracing enabled: exporting spans over OTLP")
    return True
