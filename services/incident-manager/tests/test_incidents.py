"""Tests for the incident API: create, list, get, status lifecycle, severity and notes."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

VALID = {"title": "Payments returning 5xx", "service": "payments", "severity": "sev2"}
UNKNOWN_ID = "00000000-0000-0000-0000-000000000000"


def create(client, **overrides):
    response = client.post("/incidents", json={**VALID, **overrides})
    assert response.status_code == 201, response.text
    return response.json()


def patch(client, incident_id, **body):
    return client.patch(f"/incidents/{incident_id}", json=body)


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


# ---------- Create ----------

def test_create_incident_returns_it_open_with_a_created_event(client):
    body = create(client, summary="Error rate above 20 %", actor="siddhi")

    uuid.UUID(body["id"])  # a valid UUID
    assert body["status"] == "open"
    assert body["severity"] == "sev2"
    assert body["summary"] == "Error rate above 20 %"
    assert body["acknowledged_at"] is None and body["resolved_at"] is None
    assert body["started_at"] == body["created_at"]  # not given: defaults to now
    [event] = body["events"]
    assert event["kind"] == "created"
    assert event["actor"] == "siddhi"
    assert event["message"] == "Incident opened with severity sev2"


def test_create_incident_keeps_given_start_time(client):
    started = datetime(2026, 12, 6, 4, 30, tzinfo=timezone.utc)

    body = create(client, started_at=started.isoformat())

    assert parse(body["started_at"]) == started
    assert parse(body["created_at"]) > started


def test_created_incident_is_stored(client):
    body = create(client)

    response = client.get(f"/incidents/{body['id']}")

    assert response.status_code == 200
    assert response.json() == body


@pytest.mark.parametrize("bad", [
    {"title": ""},
    {"title": "x" * 201},
    {"severity": "critical"},          # must be sev1..sev4
    {"service": "Payments"},           # uppercase not allowed
    {"service": "pay ments"},
    {"service": "-payments"},
    {"started_at": "2026-12-06T10:00:00"},   # no time zone
    {"actor": ""},
])
def test_invalid_incident_is_rejected(client, bad):
    response = client.post("/incidents", json={**VALID, **bad})

    assert response.status_code == 422


def test_missing_fields_are_rejected(client):
    assert client.post("/incidents", json={}).status_code == 422


def test_start_time_in_the_future_is_rejected(client):
    future = datetime.now(timezone.utc) + timedelta(hours=1)

    response = client.post("/incidents", json={**VALID, "started_at": future.isoformat()})

    assert response.status_code == 422
    assert "future" in response.text


# ---------- Get / list ----------

def test_unknown_incident_returns_404(client):
    response = client.get(f"/incidents/{UNKNOWN_ID}")

    assert response.status_code == 404
    assert response.json() == {"detail": f"Incident '{UNKNOWN_ID}' not found"}


def test_malformed_id_returns_422(client):
    assert client.get("/incidents/not-a-uuid").status_code == 422


def test_list_is_empty_at_first(client):
    response = client.get("/incidents")

    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0, "limit": 50, "offset": 0}


def test_list_returns_newest_first_without_events(client):
    first = create(client, title="first")
    second = create(client, title="second")

    body = client.get("/incidents").json()

    assert [i["id"] for i in body["items"]] == [second["id"], first["id"]]
    assert body["total"] == 2
    assert "events" not in body["items"][0]


def test_list_filters(client):
    a = create(client, service="payments", severity="sev1")
    b = create(client, service="orders", severity="sev3")
    patch(client, b["id"], status="acknowledged")

    def ids(query):
        return [i["id"] for i in client.get(f"/incidents?{query}").json()["items"]]

    assert ids("service=payments") == [a["id"]]
    assert ids("severity=sev3") == [b["id"]]
    assert ids("status=acknowledged") == [b["id"]]
    assert ids("status=open&service=payments") == [a["id"]]
    assert ids("status=closed") == []


def test_list_pagination(client):
    created = [create(client, title=f"incident {n}")["id"] for n in range(5)]
    newest_first = list(reversed(created))

    body = client.get("/incidents?limit=2&offset=2").json()

    assert [i["id"] for i in body["items"]] == newest_first[2:4]
    assert body["total"] == 5
    assert (body["limit"], body["offset"]) == (2, 2)


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "offset=-1", "status=done", "severity=high"])
def test_invalid_list_query_is_rejected(client, query):
    assert client.get(f"/incidents?{query}").status_code == 422


# ---------- Status lifecycle ----------

def test_full_lifecycle_sets_timestamps_and_timeline(client):
    incident = create(client)
    iid = incident["id"]

    acked = patch(client, iid, status="acknowledged", actor="siddhi").json()
    resolved = patch(client, iid, status="resolved", actor="siddhi").json()
    closed = patch(client, iid, status="closed", actor="siddhi").json()

    assert acked["status"] == "acknowledged" and acked["acknowledged_at"]
    assert resolved["status"] == "resolved" and resolved["resolved_at"]
    assert closed["status"] == "closed" and closed["closed_at"]
    assert parse(closed["acknowledged_at"]) <= parse(closed["resolved_at"]) <= parse(closed["closed_at"])
    assert closed["updated_at"] == closed["closed_at"]
    assert [e["message"] for e in closed["events"]] == [
        "Incident opened with severity sev2",
        "Status changed from open to acknowledged",
        "Status changed from acknowledged to resolved",
        "Status changed from resolved to closed",
    ]


def test_open_incident_can_be_resolved_without_acknowledging(client):
    incident = create(client)

    response = patch(client, incident["id"], status="resolved")

    assert response.status_code == 200
    assert response.json()["acknowledged_at"] is None


def test_reopen_clears_resolved_time(client):
    iid = create(client)["id"]
    patch(client, iid, status="resolved")

    body = patch(client, iid, status="open").json()

    assert body["status"] == "open"
    assert body["resolved_at"] is None
    assert body["events"][-1]["message"] == "Incident reopened (was resolved)"


@pytest.mark.parametrize("path, target", [
    ([], "closed"),                                  # open -> closed: must resolve first
    ([], "open"),                                    # same status
    (["acknowledged"], "open"),                      # can't go back to open
    (["acknowledged"], "acknowledged"),
    (["resolved"], "acknowledged"),
    (["resolved", "closed"], "open"),                # closed is final
    (["resolved", "closed"], "resolved"),
])
def test_invalid_transitions_return_409_and_change_nothing(client, path, target):
    iid = create(client)["id"]
    for step in path:
        assert patch(client, iid, status=step).status_code == 200
    before = client.get(f"/incidents/{iid}").json()

    response = patch(client, iid, status=target, severity="sev1")

    assert response.status_code == 409
    assert "Cannot change status" in response.json()["detail"]
    assert client.get(f"/incidents/{iid}").json() == before  # severity not changed either


def test_closed_incident_error_says_it_is_final(client):
    iid = create(client)["id"]
    patch(client, iid, status="resolved")
    patch(client, iid, status="closed")

    detail = patch(client, iid, status="open").json()["detail"]

    assert "closed is final" in detail


# ---------- Severity and validation of updates ----------

def test_severity_change_is_recorded(client):
    iid = create(client, severity="sev3")["id"]

    body = patch(client, iid, severity="sev1", actor="siddhi").json()

    assert body["severity"] == "sev1"
    event = body["events"][-1]
    assert event["kind"] == "severity_changed"
    assert event["message"] == "Severity changed from sev3 to sev1"


def test_same_severity_adds_no_event(client):
    incident = create(client)

    body = patch(client, incident["id"], severity="sev2").json()

    assert len(body["events"]) == 1
    assert body["updated_at"] == incident["updated_at"]


def test_status_and_severity_together(client):
    iid = create(client)["id"]

    body = patch(client, iid, status="acknowledged", severity="sev1").json()

    assert (body["status"], body["severity"]) == ("acknowledged", "sev1")
    assert [e["kind"] for e in body["events"]] == ["created", "status_changed", "severity_changed"]


@pytest.mark.parametrize("body", [{}, {"actor": "x"}, {"status": "done"}, {"severity": "sev5"}])
def test_invalid_update_is_rejected(client, body):
    iid = create(client)["id"]

    assert client.patch(f"/incidents/{iid}", json=body).status_code == 422


def test_update_unknown_incident_returns_404(client):
    assert patch(client, UNKNOWN_ID, status="acknowledged").status_code == 404


# ---------- Notes ----------

def test_add_note(client):
    iid = create(client)["id"]

    response = client.post(f"/incidents/{iid}/notes",
                           json={"message": "Rolled back to sha-1e80dcd", "actor": "siddhi"})

    assert response.status_code == 201
    note = response.json()
    assert (note["kind"], note["message"], note["actor"]) == ("note", "Rolled back to sha-1e80dcd", "siddhi")
    timeline = client.get(f"/incidents/{iid}").json()["events"]
    assert timeline[-1] == note


def test_notes_are_allowed_on_closed_incidents(client):
    # Postmortem findings are often added after closing.
    iid = create(client)["id"]
    patch(client, iid, status="resolved")
    patch(client, iid, status="closed")

    assert client.post(f"/incidents/{iid}/notes", json={"message": "postmortem done"}).status_code == 201


@pytest.mark.parametrize("body", [{}, {"message": ""}, {"message": "x" * 5001}])
def test_invalid_note_is_rejected(client, body):
    iid = create(client)["id"]

    assert client.post(f"/incidents/{iid}/notes", json=body).status_code == 422


def test_note_on_unknown_incident_returns_404(client):
    assert client.post(f"/incidents/{UNKNOWN_ID}/notes", json={"message": "hi"}).status_code == 404
