"""Tests for GET /incidents/{id}/postmortem (the Markdown postmortem draft)."""

import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import postmortem
from tests.test_webhook import alert, resolve, send

TEMPLATE = Path(__file__).resolve().parents[3] / "docs" / "postmortems" / "TEMPLATE.md"
RUNBOOK_BASE = "https://github.com/Siddhiayare03/IncidentLens/blob/main"


def headings(markdown: str) -> list[str]:
    return re.findall(r"^## (.+)$", markdown, flags=re.MULTILINE)


def draft(client, incident_id) -> str:
    response = client.get(f"/incidents/{incident_id}/postmortem")
    assert response.status_code == 200
    return response.text


def manual_incident(client, **fields) -> str:
    body = {"title": "Orders slow", "service": "orders", "severity": "sev3", **fields}
    return client.post("/incidents", json=body).json()["id"]


def test_unknown_incident_is_404(client):
    response = client.get(f"/incidents/{uuid.uuid4()}/postmortem")

    assert response.status_code == 404


def test_draft_is_markdown_with_every_section_in_order(client):
    response = client.get(f"/incidents/{manual_incident(client)}/postmortem")

    assert response.headers["content-type"] == "text/markdown; charset=utf-8"
    assert response.text.startswith("# Postmortem: Orders slow\n")
    assert headings(response.text) == list(postmortem.SECTIONS)


def test_template_has_the_same_sections_as_the_draft():
    # If this fails, docs/postmortems/TEMPLATE.md and app/postmortem.py have drifted apart.
    assert headings(TEMPLATE.read_text(encoding="utf-8")) == list(postmortem.SECTIONS)


def test_resolved_alert_incident_is_filled_in(client):
    a = alert(name="IncidentLensImagePullFailure", service="orders",
              starts=(datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat())
    a["annotations"]["runbook"] = "docs/runbooks/incidentlens-image-pull-failure.md"
    iid = send(client, a).json()["results"][0]["incident_id"]
    detected = datetime.fromisoformat(client.get(f"/incidents/{iid}").json()["detected_at"])
    client.patch(f"/incidents/{iid}", json={"started_at": (detected - timedelta(minutes=10)).isoformat()})
    client.patch(f"/incidents/{iid}", json={"status": "acknowledged", "actor": "siddhi"})
    send(client, resolve(a, ends=(detected + timedelta(minutes=20)).isoformat()))

    text = draft(client, iid)

    assert "Warning" not in text
    assert "| Status | resolved |" in text
    assert "| Opened by | alertmanager |" in text
    assert "| Time to detect | problem began → monitoring noticed | 10 min 0 s |" in text
    assert "| Time to recover | problem began → users no longer affected | 30 min 0 s |" in text
    assert "**Duration (problem began → recovered):** 30 min 0 s" in text
    # Runbook link from the alert's annotation:
    assert (f"[incidentlens-image-pull-failure.md]({RUNBOOK_BASE}/docs/runbooks/"
            "incidentlens-image-pull-failure.md)") in text
    # The timeline starts with the corrected start time, then the recorded events in order.
    timeline = text.split("## Timeline")[1].split("## Detection")[0]
    rows = [line for line in timeline.splitlines() if line.startswith("| 20")]
    assert "Problem began" in rows[0]
    kinds = [re.search(r"\| (\w+):", row).group(1) for row in rows[1:]]
    assert kinds == ["created", "alert_firing", "start_time_changed", "status_changed",
                     "alert_resolved", "status_changed"]
    assert "| siddhi |" in rows[4]


def test_open_incident_has_a_warning_and_no_recovery_time(client):
    iid = send(client, alert()).json()["results"][0]["incident_id"]

    text = draft(client, iid)

    assert "> **Warning:** this incident is still **open**." in text
    assert "| Time to recover | problem began → users no longer affected | – |" in text
    # started_at == detected_at: the draft explains why time to detect is 0.
    assert "Time to detect is 0 because `started_at` was never corrected" in text


def test_manual_incident_has_no_alerts_and_no_detection_time(client):
    text = draft(client, manual_incident(client, summary="Checkout takes 3 s"))

    assert "No alerts are attached (the incident was opened by hand)." in text
    assert "| Time to detect | problem began → monitoring noticed | – |" in text
    assert "Recorded summary: Checkout takes 3 s" in text


def test_problem_began_comes_first_when_it_is_the_creation_time(client):
    text = draft(client, manual_incident(client))   # started_at = created_at, same instant

    rows = [line for line in text.splitlines() if line.startswith("| 20")]
    assert "Problem began" in rows[0]
    assert "created:" in rows[1]


def test_user_text_cannot_break_the_tables(client):
    iid = manual_incident(client, title="Orders | broken")
    client.post(f"/incidents/{iid}/notes",
                json={"message": "Tried a | b\nthen restarted", "actor": "on|call"})

    text = draft(client, iid)

    assert text.startswith("# Postmortem: Orders \\| broken\n")
    note_row = next(line for line in text.splitlines() if "note:" in line)
    assert note_row.endswith("| note: Tried a \\| b then restarted | on\\|call |")


@pytest.mark.parametrize("path, expected", [
    ("docs/alerts.md#incidentlensservicedown",
     f"[alerts.md#incidentlensservicedown]({RUNBOOK_BASE}/docs/alerts.md#incidentlensservicedown)"),
    ("javascript:alert(1)", "javascript:alert(1)"),          # not a repo path: no link
    ("docs/x.md) [evil](http://x", "docs/x.md) [evil](http://x"),
    (None, "–"),
])
def test_runbook_links_only_for_repository_paths(path, expected):
    assert postmortem._runbook_link(path, RUNBOOK_BASE + "/") == expected


@pytest.mark.parametrize("seconds, expected", [
    (0, "0 s"), (59, "59 s"), (208, "3 min 28 s"), (3600, "1 h 0 min"), (5432, "1 h 30 min"),
    (-5, "0 s"),
])
def test_duration(seconds, expected):
    start = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)

    assert postmortem.duration(start, start + timedelta(seconds=seconds)) == expected


def test_duration_with_a_missing_time():
    assert postmortem.duration(None, datetime.now(timezone.utc)) == "–"
