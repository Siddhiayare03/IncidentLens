"""Tests for POST /webhooks/alertmanager: auth, deduplication, correlation, severity,
auto-resolve, reopen, idempotency and concurrency."""

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import func, select, update
from sqlalchemy.orm import sessionmaker

from app import alert_ingest
from app.config import get_settings
from app.db_models import Incident, IncidentAlert
from app.models import AlertmanagerWebhook

TOKEN = os.environ["WEBHOOK_TOKEN"]
AUTH = {"Authorization": f"Bearer {TOKEN}"}
URL = "/webhooks/alertmanager"


def ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def alert(name="IncidentLensServiceDown", service="payments", status="firing", fp=None,
          starts=None, ends=None, severity="critical", summary=None):
    return {
        "status": status,
        "labels": {"alertname": name, "service": service, "severity": severity,
                   "namespace": "incidentlens"},
        "annotations": {"summary": summary or f"{service}: {name}",
                        "description": f"Description of {name}", "runbook": "docs/alerts.md"},
        "startsAt": starts or ago(10),
        "endsAt": ends or "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus/graph",
        "fingerprint": fp or f"{name}-{service}",
    }


def payload(*alerts):
    return {"version": "4", "status": alerts[0]["status"], "receiver": "incident-manager",
            "groupKey": "{}:{}", "truncatedAlerts": 0, "groupLabels": {}, "commonLabels": {},
            "commonAnnotations": {}, "externalURL": "http://alertmanager", "alerts": list(alerts)}


def send(client, *alerts, headers=AUTH):
    return client.post(URL, json=payload(*alerts), headers=headers)


def resolve(a, ends=None):
    return {**a, "status": "resolved", "endsAt": ends or ago(1)}


def incident(client, incident_id):
    return client.get(f"/incidents/{incident_id}").json()


def all_incidents(client):
    return client.get("/incidents").json()["items"]


def sample(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


# ---------- Authentication and validation ----------

@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token-value-123"},
                                     {"Authorization": f"Basic {TOKEN}"}])
def test_missing_or_wrong_token_is_rejected(client, headers):
    response = send(client, alert(), headers=headers)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert all_incidents(client) == []


@pytest.mark.parametrize("change", [
    lambda p: p.update(version="3"),
    lambda p: p.update(alerts=[]),
    lambda p: p["alerts"][0]["labels"].pop("alertname"),
    lambda p: p["alerts"][0].update(startsAt="2026-12-06T10:00:00"),   # no time zone
    lambda p: p["alerts"][0].update(status="pending"),
])
def test_invalid_payload_is_rejected(client, change):
    body = payload(alert())
    change(body)

    assert client.post(URL, json=body, headers=AUTH).status_code == 422


def test_database_down_returns_503_so_alertmanager_retries(client_without_database):
    response = client_without_database.post(URL, json=payload(alert()), headers=AUTH)

    assert response.status_code == 503


# ---------- New incidents ----------

def test_firing_alert_opens_a_classified_incident(client):
    starts = ago(10)

    response = send(client, alert(starts=starts, summary="payments is down"))

    assert response.status_code == 200
    [result] = response.json()["results"]
    assert result["action"] == "created"
    body = incident(client, result["incident_id"])
    assert body["source"] == "alertmanager"
    assert body["service"] == "payments"
    assert body["title"] == "payments is down"   # summary already names the service
    assert body["summary"] == "Description of IncidentLensServiceDown"
    assert body["severity"] == "sev1"
    assert body["status"] == "open"
    assert datetime.fromisoformat(body["detected_at"]) == datetime.fromisoformat(starts)
    assert body["started_at"] == body["detected_at"]
    [a] = body["alerts"]
    assert (a["alertname"], a["status"], a["category"], a["severity"]) == (
        "IncidentLensServiceDown", "firing", "outage", "sev1")
    assert a["ends_at"] is None   # Alertmanager's "0001-01-01" means "no end yet"
    assert [e["kind"] for e in body["events"]] == ["created", "alert_firing"]
    assert body["events"][0]["message"] == (
        "Incident opened with severity sev1 (IncidentLensServiceDown is an outage alert "
        "on tier-1 service payments)")
    assert body["events"][0]["actor"] == "alertmanager"


def test_title_gets_the_service_name_when_the_summary_lacks_it(client):
    [result] = send(client, alert(summary="Error rate above 5 %")).json()["results"]

    assert incident(client, result["incident_id"])["title"] == "payments: Error rate above 5 %"


def test_alert_without_service_label_goes_to_unknown(client):
    a = alert()
    del a["labels"]["service"]

    [result] = send(client, a).json()["results"]

    assert incident(client, result["incident_id"])["service"] == "unknown"


# ---------- Deduplication and correlation ----------

def test_same_notification_twice_changes_nothing(client):
    a = alert()
    first = send(client, a).json()["results"][0]
    before = incident(client, first["incident_id"])

    second = send(client, a).json()["results"][0]

    assert second["action"] == "duplicate"
    assert second["incident_id"] == first["incident_id"]
    after = incident(client, first["incident_id"])
    assert after["events"] == before["events"]
    assert len(all_incidents(client)) == 1


def test_other_alerts_for_the_same_service_join_the_incident(client):
    first = send(client, alert("IncidentLensContainerRestarting", severity="warning")).json()["results"][0]

    second = send(client, alert("IncidentLensHighErrorRate")).json()["results"][0]

    assert second["action"] == "attached"
    assert second["incident_id"] == first["incident_id"]
    body = incident(client, first["incident_id"])
    assert len(body["alerts"]) == 2
    assert len(all_incidents(client)) == 1


def test_worse_alert_raises_severity_but_milder_one_never_lowers_it(client):
    iid = send(client, alert("IncidentLensContainerRestarting", severity="warning")).json()["results"][0]["incident_id"]
    assert incident(client, iid)["severity"] == "sev2"

    send(client, alert("IncidentLensServiceDown"))
    send(client, alert("IncidentLensCPUThrottling", severity="warning"))

    body = incident(client, iid)
    assert body["severity"] == "sev1"
    raised = [e for e in body["events"] if e["kind"] == "severity_changed"]
    assert [e["message"] for e in raised] == [
        "Severity changed from sev2 to sev1 (raised: IncidentLensServiceDown is an outage alert "
        "on tier-1 service payments)"]


def test_earlier_alert_moves_detection_time_back(client):
    iid = send(client, alert("IncidentLensHighErrorRate", starts=ago(5))).json()["results"][0]["incident_id"]
    earlier = ago(12)

    send(client, alert("IncidentLensServiceDown", starts=earlier))

    body = incident(client, iid)
    assert datetime.fromisoformat(body["detected_at"]) == datetime.fromisoformat(earlier)
    assert body["started_at"] == body["detected_at"]


def test_different_services_get_separate_incidents(client):
    results = send(client, alert(service="payments"), alert(service="orders")).json()["results"]

    assert [r["action"] for r in results] == ["created", "created"]
    assert results[0]["incident_id"] != results[1]["incident_id"]


def test_one_notification_with_two_alerts_for_one_service_makes_one_incident(client):
    results = send(client, alert("IncidentLensServiceDown"), alert("IncidentLensNoAvailablePods")).json()["results"]

    assert [r["action"] for r in results] == ["created", "attached"]
    assert len(all_incidents(client)) == 1


def test_manual_incidents_do_not_absorb_alerts(client):
    client.post("/incidents", json={"title": "Checking payments", "service": "payments", "severity": "sev3"})

    [result] = send(client, alert()).json()["results"]

    assert result["action"] == "created"
    assert len(all_incidents(client)) == 2


def test_acknowledged_incident_still_collects_alerts(client):
    iid = send(client, alert("IncidentLensHighErrorRate")).json()["results"][0]["incident_id"]
    client.patch(f"/incidents/{iid}", json={"status": "acknowledged"})

    [result] = send(client, alert("IncidentLensServiceDown")).json()["results"]

    assert (result["action"], result["incident_id"]) == ("attached", iid)


# ---------- Resolving ----------

def test_incident_auto_resolves_when_all_alerts_clear(client):
    down = alert("IncidentLensServiceDown", starts=ago(20))
    errors = alert("IncidentLensHighErrorRate", starts=ago(18))
    iid = send(client, down, errors).json()["results"][0]["incident_id"]

    send(client, resolve(down, ends=ago(6)))
    assert incident(client, iid)["status"] == "open"     # one alert still firing

    last_clear = ago(4)
    [result] = send(client, resolve(errors, ends=last_clear)).json()["results"]

    assert result["action"] == "resolved"
    body = incident(client, iid)
    assert body["status"] == "resolved"
    assert datetime.fromisoformat(body["resolved_at"]) == datetime.fromisoformat(last_clear)
    assert {a["status"] for a in body["alerts"]} == {"resolved"}
    assert body["events"][-1]["message"] == "Auto-resolved: all alerts cleared"
    assert body["events"][-1]["actor"] == "alertmanager"


def test_resolved_alert_never_seen_is_ignored(client):
    [result] = send(client, resolve(alert())).json()["results"]

    assert result == {"fingerprint": "IncidentLensServiceDown-payments",
                      "alertname": "IncidentLensServiceDown",
                      "action": "resolved_unknown", "incident_id": None}
    assert all_incidents(client) == []


def test_resolved_notification_twice_changes_nothing(client):
    a = alert()
    iid = send(client, a).json()["results"][0]["incident_id"]
    send(client, resolve(a))
    before = incident(client, iid)

    [result] = send(client, resolve(a)).json()["results"]

    assert result["action"] == "already_resolved"
    assert incident(client, iid)["events"] == before["events"]


def test_manually_resolved_incident_is_not_auto_resolved_again(client):
    a = alert()
    iid = send(client, a).json()["results"][0]["incident_id"]
    client.patch(f"/incidents/{iid}", json={"status": "resolved"})

    send(client, resolve(a))

    statuses = [e for e in incident(client, iid)["events"] if e["kind"] == "status_changed"]
    assert len(statuses) == 1


# ---------- Reopen (flapping) ----------

def test_alert_firing_again_soon_after_resolve_reopens_the_incident(client):
    first = alert(starts=ago(30))
    iid = send(client, first).json()["results"][0]["incident_id"]
    send(client, resolve(first, ends=ago(10)))

    [result] = send(client, alert(starts=ago(2))).json()["results"]   # same alert, new start

    assert (result["action"], result["incident_id"]) == ("reopened", iid)
    body = incident(client, iid)
    assert body["status"] == "open"
    assert body["resolved_at"] is None
    assert len(body["alerts"]) == 2
    assert "fired again 10 min after" in [e for e in body["events"] if e["kind"] == "status_changed"][-1]["message"]


def test_alert_firing_long_after_resolve_opens_a_new_incident(client):
    first = alert(starts=ago(90))
    old = send(client, first).json()["results"][0]["incident_id"]
    send(client, resolve(first, ends=ago(45)))   # more than 30 minutes ago

    [result] = send(client, alert(starts=ago(2))).json()["results"]

    assert result["action"] == "created"
    assert result["incident_id"] != old


def test_closed_incident_is_never_reopened(client):
    first = alert(starts=ago(30))
    iid = send(client, first).json()["results"][0]["incident_id"]
    send(client, resolve(first, ends=ago(10)))
    client.patch(f"/incidents/{iid}", json={"status": "closed"})

    [result] = send(client, alert(starts=ago(2))).json()["results"]

    assert result["action"] == "created"


# ---------- Concurrency ----------

def test_simultaneous_webhooks_for_one_service_make_exactly_one_incident(engine, client):
    """Eight notifications for payments arrive at the same moment, each with its own alert.

    Without the unique index (or the retry), this would create several incidents.
    """
    settings = get_settings()
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    start = threading.Barrier(8)

    def deliver(n: int) -> str:
        body = AlertmanagerWebhook.model_validate(payload(alert(fp=f"fp-{n}", starts=ago(5))))
        with factory() as session:
            start.wait()   # all threads go at once
            [result] = alert_ingest.ingest(session, body, settings)
            return result.action

    with ThreadPoolExecutor(max_workers=8) as pool:
        actions = list(pool.map(deliver, range(8)))

    assert sorted(actions) == ["attached"] * 7 + ["created"]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Incident)) == 1
        assert len(session.scalars(select(Incident)).one().alerts) == 8


# ---------- Metrics ----------

def test_webhook_actions_are_counted(client):
    before_created = sample("incident_webhook_alerts_total", {"action": "created"})
    before_dup = sample("incident_webhook_alerts_total", {"action": "duplicate"})
    a = alert()

    send(client, a)
    send(client, a)

    assert sample("incident_webhook_alerts_total", {"action": "created"}) == before_created + 1
    assert sample("incident_webhook_alerts_total", {"action": "duplicate"}) == before_dup + 1


def test_rejected_webhook_counts_nothing(client):
    before = sample("incident_webhook_alerts_total", {"action": "created"})

    send(client, alert(), headers={})

    assert sample("incident_webhook_alerts_total", {"action": "created"}) == before


def test_active_incidents_gauge_reads_the_database(client):
    send(client, alert(service="payments"), alert(service="orders"))
    send(client, alert("IncidentLensHighLatency", service="inventory", severity="warning"))

    text = client.get("/metrics").text

    assert 'incidents_active{severity="sev1"} 2.0' in text
    assert 'incidents_active{severity="sev3"} 1.0' in text
    assert 'incidents_active{severity="sev4"} 0.0' in text


def test_time_to_resolve_is_observed_on_auto_resolve(client):
    before = sample("incident_time_to_resolve_seconds_count", {"severity": "sev1"})
    a = alert(starts=ago(20))
    send(client, a)

    send(client, resolve(a, ends=ago(5)))

    assert sample("incident_time_to_resolve_seconds_count", {"severity": "sev1"}) == before + 1
    # 15 minutes: lands in the 1800 s bucket but not the 600 s one.
    labels = {"severity": "sev1"}
    assert sample("incident_time_to_resolve_seconds_bucket", {**labels, "le": "1800.0"}) >= 1


def test_ids_in_results_are_real_incidents(client):
    [result] = send(client, alert()).json()["results"]

    uuid.UUID(result["incident_id"])
    assert client.get(f"/incidents/{result['incident_id']}").status_code == 200


# ---------- Stale alerts (found in the 4.6 chaos drills) ----------

def _age_alert(engine, fingerprint, hours):
    """Pretend Alertmanager last sent this alert `hours` ago."""
    with engine.begin() as conn:
        conn.execute(
            update(IncidentAlert).where(IncidentAlert.fingerprint == fingerprint)
            .values(last_seen_at=datetime.now(timezone.utc) - timedelta(hours=hours))
        )


def test_stale_incident_is_resolved_and_a_new_alert_gets_its_own_incident(engine, client):
    # Yesterday's alert: its "resolved" notification was lost (cluster shut down).
    old_alert = alert("IncidentLensAvailabilityBudgetSlowBurn", service="orders", starts=ago(24 * 60))
    old_id = send(client, old_alert).json()["results"][0]["incident_id"]
    _age_alert(engine, old_alert["fingerprint"], hours=22)

    [result] = send(client, alert("IncidentLensImagePullFailure", service="orders", starts=ago(3))).json()["results"]

    assert result["action"] == "created"
    assert result["incident_id"] != old_id
    old = incident(client, old_id)
    assert old["status"] == "resolved"
    assert old["alerts"][0]["status"] == "resolved"
    messages = [e["message"] for e in old["events"]]
    assert any("presumed resolved: no notification from Alertmanager for 22.0 h" in m for m in messages)
    assert "Auto-resolved: its alerts went stale" in messages
    # Resolved when it was last heard of, not now: MTTR isn't stretched by the lost notification.
    assert datetime.fromisoformat(old["resolved_at"]) < datetime.now(timezone.utc) - timedelta(hours=21)


def test_recent_alert_is_not_stale_and_still_correlates(engine, client):
    first = alert("IncidentLensHighErrorRate", service="orders", starts=ago(120))
    iid = send(client, first).json()["results"][0]["incident_id"]
    _age_alert(engine, first["fingerprint"], hours=1)   # re-sent an hour ago: normal

    [result] = send(client, alert("IncidentLensHighLatency", service="orders", starts=ago(2))).json()["results"]

    assert (result["action"], result["incident_id"]) == ("attached", iid)
    assert incident(client, iid)["status"] == "open"


def test_only_stale_alerts_expire_the_incident_stays_open_if_another_still_fires(engine, client):
    stale = alert("IncidentLensHighErrorRate", service="orders", starts=ago(600))
    fresh = alert("IncidentLensHighLatency", service="orders", starts=ago(30))
    iid = send(client, stale, fresh).json()["results"][0]["incident_id"]
    _age_alert(engine, stale["fingerprint"], hours=5)

    [result] = send(client, alert("IncidentLensOOMKilled", service="orders", starts=ago(1))).json()["results"]

    assert (result["action"], result["incident_id"]) == ("attached", iid)
    body = incident(client, iid)
    assert body["status"] == "open"
    statuses = {a["alertname"]: a["status"] for a in body["alerts"]}
    assert statuses == {"IncidentLensHighErrorRate": "resolved", "IncidentLensHighLatency": "firing",
                        "IncidentLensOOMKilled": "firing"}
