"""RCA reports: POST and GET /incidents/{id}/rca, the timeline event, the postmortem section."""

import uuid

import pytest
from sqlalchemy import text

TOKEN = "test-rca-token-0123456789"   # tests/conftest.py sets RCA_TOKEN to this
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def report_body(**overrides) -> dict:
    body = {
        "method": "rules-v1",
        "conclusion": "root_cause",
        "root_cause": "oom",
        "title": "The container runs out of memory (OOMKilled)",
        "confidence": 0.95,
        "summary": "Probable root cause: The container runs out of memory (oom, confidence 95%; evidence E3, E9).",
        "report": {
            "root_cause": {"cause": "oom", "triggered_by": ["E3"], "supporting": ["E9"],
                           "runbook": "docs/runbooks/incidentlens-oom-killed.md"},
            "contributing": [{"cause": "chaos_experiment", "title": "A chaos experiment switch is on"}],
            "evidence": [
                {"id": "E3", "summary": "payments-1/payments restarted after OOMKilled (exit code 137)."},
                {"id": "E9", "summary": "memory used up to 99 % of the limit."},
            ],
        },
    }
    body.update(overrides)
    return body


@pytest.fixture
def incident_id(client) -> str:
    body = {"title": "payments OOMKilled", "service": "payments", "severity": "sev2"}
    return client.post("/incidents", json=body).json()["id"]


def post_rca(client, incident_id, headers=AUTH, **overrides):
    return client.post(f"/incidents/{incident_id}/rca", json=report_body(**overrides), headers=headers)


def test_store_and_read_a_report(client, incident_id):
    response = post_rca(client, incident_id)

    assert response.status_code == 201
    stored = response.json()
    assert stored["root_cause"] == "oom" and stored["confidence"] == 0.95
    fetched = client.get(f"/incidents/{incident_id}/rca").json()
    assert fetched == stored
    assert fetched["report"]["evidence"][0]["id"] == "E3"


def test_report_is_noted_in_the_timeline_without_changing_the_status(client, incident_id):
    post_rca(client, incident_id)

    incident = client.get(f"/incidents/{incident_id}").json()
    assert incident["status"] == "open"
    event = incident["events"][-1]
    assert event["kind"] == "rca_attached"
    assert event["actor"] == "investigator"
    assert event["message"] == "RCA (rules-v1): probable root cause oom (95% confidence)"


def test_inconclusive_report(client, incident_id):
    response = post_rca(client, incident_id, conclusion="inconclusive", root_cause=None,
                        title=None, confidence=None, summary="Inconclusive: no evidence is abnormal.")

    assert response.status_code == 201
    events = client.get(f"/incidents/{incident_id}").json()["events"]
    assert events[-1]["message"] == "RCA (rules-v1): inconclusive"


def test_the_newest_report_wins(client, incident_id):
    post_rca(client, incident_id, conclusion="inconclusive", root_cause=None, confidence=None)
    post_rca(client, incident_id, root_cause="bad_image", confidence=0.8)

    assert client.get(f"/incidents/{incident_id}/rca").json()["root_cause"] == "bad_image"


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer wrong-token-0123456789"},
    {"Authorization": "Bearer test-webhook-token-0123456789"},   # the webhook's token can't do this
])
def test_missing_or_wrong_token_is_rejected(client, incident_id, headers):
    response = post_rca(client, incident_id, headers=headers)

    assert response.status_code == 401
    assert client.get(f"/incidents/{incident_id}/rca").status_code == 404


@pytest.mark.parametrize("change", [
    {"conclusion": "maybe"},
    {"conclusion": "root_cause", "root_cause": None},
    {"conclusion": "inconclusive"},                      # still names root_cause "oom"
    {"confidence": 1.5},
    {"method": ""},
    {"summary": ""},
    {"report": "not an object"},
    {"report": {"padding": "x" * (512 * 1024)}},          # too large
])
def test_invalid_report_is_rejected(client, incident_id, change):
    assert post_rca(client, incident_id, **change).status_code == 422


def test_unknown_incident_is_404(client):
    missing = uuid.uuid4()
    assert post_rca(client, missing).status_code == 404
    assert client.get(f"/incidents/{missing}/rca").status_code == 404


def test_no_report_yet_is_404(client, incident_id):
    response = client.get(f"/incidents/{incident_id}/rca")
    assert response.status_code == 404
    assert "no RCA report yet" in response.json()["detail"]


def test_reports_are_deleted_with_their_incident(client, engine, incident_id):
    post_rca(client, incident_id)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM incidents WHERE id = :id"), {"id": incident_id})
        assert conn.execute(text("SELECT count(*) FROM rca_reports")).scalar_one() == 0


def test_metric_counts_reports_by_conclusion(client, incident_id):
    def count() -> float:
        for line in client.get("/metrics").text.splitlines():
            if line.startswith('incident_rca_reports_total{conclusion="root_cause"}'):
                return float(line.split()[-1])
        return 0.0

    before = count()
    post_rca(client, incident_id)
    assert count() == before + 1


# ---------- the postmortem draft ----------

def test_postmortem_shows_the_probable_root_cause_with_its_evidence(client, incident_id):
    post_rca(client, incident_id)
    markdown = client.get(f"/incidents/{incident_id}/postmortem").text
    section = markdown.split("## Root cause")[1].split("## Contributing factors")[0]

    assert "**Probable root cause:** The container runs out of memory (OOMKilled) (`oom`, confidence 95%)" in section
    assert "[E3] payments-1/payments restarted after OOMKilled (exit code 137)." in section
    assert "**Set off by:** A chaos experiment switch is on" in section
    assert "[incidentlens-oom-killed.md](https://github.com/" in section
    assert "Not confirmed by a person yet" in section
    assert "_TODO: confirm or correct" in section


def test_postmortem_without_a_report_keeps_the_plain_todo(client, incident_id):
    markdown = client.get(f"/incidents/{incident_id}/postmortem").text
    section = markdown.split("## Root cause")[1].split("## Contributing factors")[0]

    assert "automated investigation" not in section
    assert "_TODO: the underlying cause" in section


def test_postmortem_neutralises_markdown_from_the_report(client, incident_id):
    post_rca(client, incident_id, title="evil | title\n# heading",
             report={"root_cause": {"triggered_by": ["E1"], "runbook": "javascript:alert(1)"},
                     "evidence": [{"id": "E1", "summary": "line one\n| injected | row |"}]})
    section = client.get(f"/incidents/{incident_id}/postmortem").text.split("## Root cause")[1]

    assert "evil \\| title # heading" in section
    assert "\n# heading" not in section
    assert "\\| injected \\| row \\|" in section
    assert "](javascript:" not in section
