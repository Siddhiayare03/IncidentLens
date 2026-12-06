"""Tests for the /metrics endpoint, request metrics and business metrics.

Metrics are global to the process, so tests compare values before and after
a request instead of expecting exact totals.
"""

from prometheus_client import REGISTRY

VALID = {"title": "Payments returning 5xx", "service": "payments", "severity": "sev2"}


def sample(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def test_metrics_endpoint_returns_prometheus_text(client):
    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# TYPE http_requests_total counter" in response.text
    assert "# TYPE http_request_duration_seconds histogram" in response.text


def test_request_is_counted_with_route_pattern_not_real_path(client):
    labels = {"method": "GET", "route": "/incidents/{incident_id}", "status": "404"}
    before = sample("http_requests_total", labels)

    client.get("/incidents/00000000-0000-0000-0000-000000000000")

    assert sample("http_requests_total", labels) == before + 1


def test_probe_and_metrics_endpoints_are_not_counted(client):
    for path in ("/health", "/ready", "/metrics"):
        client.get(path)
        assert REGISTRY.get_sample_value(
            "http_requests_total", {"method": "GET", "route": path, "status": "200"}
        ) is None


def test_database_outage_is_counted_as_503(client_without_database):
    labels = {"method": "GET", "route": "/incidents", "status": "503"}
    before = sample("http_requests_total", labels)

    client_without_database.get("/incidents")

    assert sample("http_requests_total", labels) == before + 1


def test_creating_an_incident_is_counted_by_severity(client):
    before = sample("incidents_created_total", {"severity": "sev1"})

    client.post("/incidents", json={**VALID, "severity": "sev1"})

    assert sample("incidents_created_total", {"severity": "sev1"}) == before + 1


def test_status_changes_are_counted_and_failed_ones_are_not(client):
    iid = client.post("/incidents", json=VALID).json()["id"]
    before_ack = sample("incident_status_changes_total", {"status": "acknowledged"})
    before_closed = sample("incident_status_changes_total", {"status": "closed"})

    client.patch(f"/incidents/{iid}", json={"status": "acknowledged"})
    client.patch(f"/incidents/{iid}", json={"status": "closed"})  # 409: not allowed

    assert sample("incident_status_changes_total", {"status": "acknowledged"}) == before_ack + 1
    assert sample("incident_status_changes_total", {"status": "closed"}) == before_closed
