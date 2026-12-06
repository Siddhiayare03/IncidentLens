"""Tests for GET /incidents/stats (MTTD, MTTA, MTTR) and correcting started_at."""

from datetime import datetime, timedelta, timezone

import pytest

from tests.test_webhook import ago, alert, resolve, send


def test_stats_are_empty_at_first(client):
    body = client.get("/incidents/stats").json()

    assert body["days"] == 7
    assert body["total"] == 0
    assert body["mttr"] == {"count": 0, "mean_seconds": None, "max_seconds": None}


def test_mttd_mtta_mttr_from_one_incident(client):
    # The alert fired 30 min ago; the problem really began 40 min ago (found in the logs);
    # it cleared 10 min ago.
    a = alert(starts=ago(30))
    iid = send(client, a).json()["results"][0]["incident_id"]
    detected = datetime.fromisoformat(client.get(f"/incidents/{iid}").json()["detected_at"])
    began = detected - timedelta(minutes=10)
    assert client.patch(f"/incidents/{iid}", json={"started_at": began.isoformat()}).status_code == 200
    client.patch(f"/incidents/{iid}", json={"status": "acknowledged"})
    send(client, resolve(a, ends=(detected + timedelta(minutes=20)).isoformat()))

    body = client.get("/incidents/stats").json()

    assert body["total"] == 1
    assert body["by_source"] == {"alertmanager": 1}
    assert body["by_status"] == {"resolved": 1}
    assert body["mttd"] == {"count": 1, "mean_seconds": 600.0, "max_seconds": 600.0}
    assert body["mttr"] == {"count": 1, "mean_seconds": 1800.0, "max_seconds": 1800.0}
    assert body["mtta"]["count"] == 1
    assert 29 * 60 < body["mtta"]["mean_seconds"] < 31 * 60   # acknowledged ~30 min after detection


def test_mean_and_max_over_several_incidents(client):
    for service, minutes in (("orders", 10), ("payments", 30)):
        a = alert(service=service, starts=ago(minutes + 5))
        send(client, a)
        send(client, resolve(a, ends=ago(5)))

    mttr = client.get("/incidents/stats").json()["mttr"]

    assert mttr["count"] == 2
    assert mttr["mean_seconds"] == pytest.approx(1200, abs=2)
    assert mttr["max_seconds"] == pytest.approx(1800, abs=2)


def test_manual_incidents_have_no_mttd(client):
    client.post("/incidents", json={"title": "t", "service": "orders", "severity": "sev3"})

    body = client.get("/incidents/stats").json()

    assert body["by_source"] == {"manual": 1}
    assert body["mttd"]["count"] == 0


@pytest.mark.parametrize("days", [0, 366])
def test_invalid_window_is_rejected(client, days):
    assert client.get(f"/incidents/stats?days={days}").status_code == 422


def test_list_filters_by_source(client):
    client.post("/incidents", json={"title": "t", "service": "orders", "severity": "sev3"})
    send(client, alert())

    items = client.get("/incidents?source=alertmanager").json()["items"]

    assert [i["source"] for i in items] == ["alertmanager"]


# ---------- Correcting started_at ----------

def test_started_at_cannot_be_after_detection(client):
    iid = send(client, alert(starts=ago(30))).json()["results"][0]["incident_id"]

    response = client.patch(f"/incidents/{iid}", json={"started_at": ago(20)})

    assert response.status_code == 422
    assert "cannot be later than when the incident was detected" in response.json()["detail"]


def test_started_at_cannot_be_in_the_future(client):
    iid = client.post("/incidents", json={"title": "t", "service": "orders", "severity": "sev3"}).json()["id"]
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    assert client.patch(f"/incidents/{iid}", json={"started_at": future}).status_code == 422


def test_started_at_correction_is_in_the_timeline(client):
    iid = client.post("/incidents", json={"title": "t", "service": "orders", "severity": "sev3"}).json()["id"]

    body = client.patch(f"/incidents/{iid}", json={"started_at": ago(60), "actor": "siddhi"}).json()

    event = body["events"][-1]
    assert event["kind"] == "start_time_changed"
    assert event["actor"] == "siddhi"
    assert event["message"].startswith("Start time corrected from ")
