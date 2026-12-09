"""The HTTP API: health endpoints and POST /investigations/evidence."""

from tests.fakes import INCIDENT_ID


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "investigator", "version": "0.1.0"}


def test_ready(client):
    assert client.get("/ready").json() == {"status": "ready", "service": "investigator"}


def test_metrics_endpoint_lists_collector_metrics(client):
    client.post("/investigations/evidence", json={"incident_id": INCIDENT_ID})
    body = client.get("/metrics").text
    assert "investigator_collector_duration_seconds" in body
    assert "investigator_evidence_items_total" in body


def test_evidence_bundle_for_an_incident(client):
    response = client.post("/investigations/evidence", json={"incident_id": INCIDENT_ID})
    assert response.status_code == 200
    bundle = response.json()
    assert bundle["service"] == "payments"
    assert bundle["errors"] == []
    ids = [e["id"] for e in bundle["evidence"]]
    assert ids == [f"E{i}" for i in range(1, len(ids) + 1)]
    assert bundle["evidence"][0]["kind"] == "incident.summary"
    kinds = {e["kind"] for e in bundle["evidence"]}
    assert {"k8s.workload", "k8s.pods", "k8s.events", "k8s.rollouts",
            "metric.memory_vs_limit", "logs.errors", "traces.problems"} <= kinds


def test_every_evidence_item_says_how_to_check_it(client):
    bundle = client.post("/investigations/evidence", json={"incident_id": INCIDENT_ID}).json()
    for item in bundle["evidence"]:
        assert item["query"], f"{item['id']} ({item['kind']}) has no query"
        assert item["summary"]


def test_unknown_incident_is_404(client):
    response = client.post("/investigations/evidence",
                           json={"incident_id": "99999999-9999-9999-9999-999999999999"})
    assert response.status_code == 404


def test_invalid_incident_id_is_422(client):
    assert client.post("/investigations/evidence", json={"incident_id": "not-a-uuid"}).status_code == 422


def test_incident_manager_down_is_502(client, world):
    world.broken.add("incident-manager")
    response = client.post("/investigations/evidence", json={"incident_id": INCIDENT_ID})
    assert response.status_code == 502


def test_a_broken_source_is_reported_not_fatal(client, world):
    world.broken.add("loki")
    response = client.post("/investigations/evidence", json={"incident_id": INCIDENT_ID})
    assert response.status_code == 200
    bundle = response.json()
    assert [e["collector"] for e in bundle["errors"]] == ["loki"]
    assert "503" in bundle["errors"][0]["message"]
    kinds = {e["kind"] for e in bundle["evidence"]}
    assert "logs.errors" not in kinds
    assert "k8s.pods" in kinds  # the other sources still delivered


def test_investigator_never_writes(client, world):
    client.post("/investigations/evidence", json={"incident_id": INCIDENT_ID})
    assert world.requests, "no requests were made"
    assert {r.method for r in world.requests} == {"GET"}
