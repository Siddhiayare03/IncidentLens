"""Tests for the /metrics endpoint and request metrics.

Metrics are global to the process, so tests compare values before and after
a request instead of expecting exact totals.
"""

from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.main import app


def sample(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def test_metrics_endpoint_returns_prometheus_text(client):
    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# TYPE http_requests_total counter" in response.text
    assert "# TYPE http_request_duration_seconds histogram" in response.text


def test_request_is_counted_with_route_pattern_not_real_path(client):
    labels = {"method": "GET", "route": "/inventory/{item_id}", "status": "404"}
    before = sample("http_requests_total", labels)

    client.get("/inventory/some-random-id")

    assert sample("http_requests_total", labels) == before + 1
    assert REGISTRY.get_sample_value(
        "http_requests_total",
        {"method": "GET", "route": "/inventory/some-random-id", "status": "404"},
    ) is None


def test_request_duration_is_recorded(client):
    labels = {"method": "GET", "route": "/inventory"}
    before = sample("http_request_duration_seconds_count", labels)

    client.get("/inventory")

    assert sample("http_request_duration_seconds_count", labels) == before + 1


def test_validation_error_is_counted_as_422(client):
    labels = {"method": "PUT", "route": "/inventory/{item_id}", "status": "422"}
    before = sample("http_requests_total", labels)

    client.put("/inventory/item-001", json={})

    assert sample("http_requests_total", labels) == before + 1


def test_unknown_path_uses_unmatched_route_label(client):
    labels = {"method": "GET", "route": "unmatched", "status": "404"}
    before = sample("http_requests_total", labels)

    client.get("/no-such-page")

    assert sample("http_requests_total", labels) == before + 1


def test_probe_and_metrics_endpoints_are_not_counted(client):
    for path in ("/health", "/ready", "/metrics"):
        client.get(path)
        assert REGISTRY.get_sample_value(
            "http_requests_total", {"method": "GET", "route": path, "status": "200"}
        ) is None


def test_unhandled_error_is_counted_as_500():
    @app.get("/test-only-crash", include_in_schema=False)
    def crash():
        raise RuntimeError("simulated failure")

    labels = {"method": "GET", "route": "/test-only-crash", "status": "500"}
    before = sample("http_requests_total", labels)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/test-only-crash")

    assert response.status_code == 500
    assert sample("http_requests_total", labels) == before + 1


# ---------- Business metrics ----------

def test_starting_stock_levels_are_published(client):
    # Other tests change the values, so only check that every sample item is published.
    for item_id in ("item-001", "item-002", "item-003"):
        assert REGISTRY.get_sample_value("inventory_stock_level", {"item_id": item_id}) is not None


def test_stock_update_sets_stock_level_gauge(client):
    client.put("/inventory/item-002", json={"name": "Mouse", "quantity": 7})

    assert sample("inventory_stock_level", {"item_id": "item-002"}) == 7


def test_invalid_stock_update_does_not_change_gauge(client):
    before = sample("inventory_stock_level", {"item_id": "item-003"})

    client.put("/inventory/item-003", json={"name": "Monitor", "quantity": -5})

    assert sample("inventory_stock_level", {"item_id": "item-003"}) == before
