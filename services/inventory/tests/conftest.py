"""Shared pytest fixtures."""

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.main import app
from app.storage import InventoryStore, get_store


@pytest.fixture(scope="session")
def _session_span_exporter() -> InMemorySpanExporter:
    """Collect spans in memory instead of sending them anywhere.

    OpenTelemetry allows the global tracer provider to be set only once per process,
    so it is created once for the whole test session.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter


@pytest.fixture
def span_exporter(_session_span_exporter: InMemorySpanExporter) -> InMemorySpanExporter:
    """The in-memory span collector, emptied before each test."""
    _session_span_exporter.clear()
    return _session_span_exporter


@pytest.fixture
def client() -> TestClient:
    """A test client that uses a fresh store (sample items only) for every test."""
    fresh_store = InventoryStore()
    app.dependency_overrides[get_store] = lambda: fresh_store
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
