"""Remediations (C4): allowlist, tokens, lifecycle, one-time claim, expiry, the audit log."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.config import Settings, get_settings
from app.main import app
from app.remediations import ALLOWLIST

REMEDIATOR = {"Authorization": "Bearer test-remediator-token-0123456789"}   # tests/conftest.py
PERSON = {"Authorization": "Bearer test-approval-token-0123456789"}
RCA = {"Authorization": "Bearer test-rca-token-0123456789"}


@pytest.fixture
def incident_id(client) -> str:
    body = {"title": "orders: container image cannot be pulled", "service": "orders", "severity": "sev4"}
    return client.post("/incidents", json=body).json()["id"]


def propose(client, incident_id, headers=REMEDIATOR, **overrides):
    body = {"action": "sync_app", "target": "orders",
            "reason": "RCA: bad_image (90 %); the app is out of sync with Git", "actor": "remediator"}
    body.update(overrides)
    return client.post(f"/incidents/{incident_id}/remediations", json=body, headers=headers)


def approve(client, rid, headers=PERSON, approver="siddhi", **extra):
    return client.post(f"/remediations/{rid}/approve", json={"approver": approver, **extra}, headers=headers)


def claim(client, rid, headers=REMEDIATOR):
    return client.post(f"/remediations/{rid}/claim", headers=headers)


def result(client, rid, outcome="dry_run", headers=REMEDIATOR):
    body = {"outcome": outcome, "summary": "dry run: would sync orders to Git",
            "details": {"prechecks": [{"name": "allowlisted", "ok": True}]}}
    return client.post(f"/remediations/{rid}/result", json=body, headers=headers)


def approved(client, incident_id) -> int:
    rid = propose(client, incident_id).json()["id"]
    assert approve(client, rid).status_code == 200
    return rid


# ------------------------------------------------------------------ the whole path
def test_propose_approve_claim_report(client, incident_id):
    created = propose(client, incident_id)
    assert created.status_code == 201
    r = created.json()
    assert (r["status"], r["source"], r["proposed_by"]) == ("proposed", "auto", "remediator")

    assert approve(client, r["id"], comment="go").json()["status"] == "approved"
    running = claim(client, r["id"]).json()
    assert running["status"] == "running" and running["claimed_at"]
    done = result(client, r["id"]).json()

    assert done["status"] == "dry_run"
    assert done["outcome"] == {"prechecks": [{"name": "allowlisted", "ok": True}]}
    assert [a["step"] for a in done["audit"]] == ["proposed", "approved", "claimed", "dry_run"]
    assert [a["actor"] for a in done["audit"]] == ["remediator", "siddhi", "remediator", "remediator"]


def test_every_step_is_on_the_incident_timeline(client, incident_id):
    rid = approved(client, incident_id)
    claim(client, rid)
    result(client, rid)

    events = [e for e in client.get(f"/incidents/{incident_id}").json()["events"] if e["kind"] == "remediation"]
    assert len(events) == 4
    assert events[1]["actor"] == "siddhi" and "approved by siddhi" in events[1]["message"]
    assert all(f"#{rid} (sync_app orders)" in e["message"] for e in events)


def test_a_person_can_propose_by_hand(client, incident_id):
    r = propose(client, incident_id, headers=PERSON, actor="siddhi",
                action="restart_deployment", target="orders").json()
    assert (r["source"], r["proposed_by"]) == ("manual", "siddhi")


# ------------------------------------------------------------------ the allowlist
@pytest.mark.parametrize("action, target", [
    ("sync_app", "postgres"), ("sync_app", "incident-manager"), ("restart_deployment", "investigator"),
    ("restart_deployment", "remediator"), ("sync_app", "incidentlens-root"),
])
def test_targets_off_the_allowlist_are_refused(client, incident_id, action, target):
    response = propose(client, incident_id, action=action, target=target)
    assert response.status_code == 422
    assert "not allowed" in response.json()["detail"]


def test_unknown_actions_are_refused(client, incident_id):
    assert propose(client, incident_id, action="delete_pod").status_code == 422
    assert propose(client, incident_id, action="run_shell", target="orders").status_code == 422


def test_the_allowlist_is_exactly_the_approved_one():
    assert ALLOWLIST == {"sync_app": {"orders", "payments", "inventory"},
                         "restart_deployment": {"orders", "payments", "inventory"}}


# ------------------------------------------------------------------ tokens: who may do what
def test_the_remediator_cannot_approve(client, incident_id):
    rid = propose(client, incident_id).json()["id"]
    assert approve(client, rid, headers=REMEDIATOR).status_code == 401
    assert client.get(f"/remediations/{rid}").json()["status"] == "proposed"


def test_a_person_cannot_claim_or_report(client, incident_id):
    rid = approved(client, incident_id)
    assert claim(client, rid, headers=PERSON).status_code == 401
    claim(client, rid)
    assert result(client, rid, headers=PERSON).status_code == 401


@pytest.mark.parametrize("headers", [{}, RCA, {"Authorization": "Bearer wrong-token-0123456789"}])
def test_other_tokens_are_refused(client, incident_id, headers):
    assert propose(client, incident_id, headers=headers).status_code == 401


def test_without_tokens_remediation_is_switched_off(client, incident_id):
    app.dependency_overrides[get_settings] = lambda: Settings(remediator_token=None, approval_token=None)
    try:
        response = propose(client, incident_id)
    finally:
        app.dependency_overrides.pop(get_settings)
    assert response.status_code == 503
    assert client.get("/incidents").status_code == 200       # the rest keeps working


def test_identical_tokens_are_refused(client, incident_id):
    same = "the-same-token-for-both-0123456789"
    app.dependency_overrides[get_settings] = lambda: Settings(remediator_token=same, approval_token=same)
    try:
        response = propose(client, incident_id, headers={"Authorization": f"Bearer {same}"})
    finally:
        app.dependency_overrides.pop(get_settings)
    assert response.status_code == 503


# ------------------------------------------------------------------ lifecycle rules
def test_a_remediation_runs_at_most_once(client, incident_id):
    rid = approved(client, incident_id)
    assert claim(client, rid).status_code == 200
    second = claim(client, rid)
    assert second.status_code == 409 and "running" in second.json()["detail"]


def test_an_unapproved_remediation_cannot_be_claimed(client, incident_id):
    rid = propose(client, incident_id).json()["id"]
    assert claim(client, rid).status_code == 409


def test_a_rejected_remediation_stays_rejected(client, incident_id):
    rid = propose(client, incident_id).json()["id"]
    rejected = client.post(f"/remediations/{rid}/reject", json={"approver": "siddhi", "comment": "not now"},
                           headers=PERSON)
    assert rejected.json()["status"] == "rejected"
    assert approve(client, rid).status_code == 409
    assert claim(client, rid).status_code == 409


def test_an_approval_can_be_withdrawn_before_the_remediator_starts(client, incident_id):
    rid = approved(client, incident_id)
    withdrawn = client.post(f"/remediations/{rid}/reject",
                            json={"approver": "siddhi", "comment": "emergency stop"}, headers=PERSON)
    assert withdrawn.status_code == 200 and withdrawn.json()["status"] == "rejected"
    steps = [(a["step"], a["message"]) for a in withdrawn.json()["audit"]]
    assert steps[-1] == ("rejected", "approval withdrawn by siddhi: emergency stop")
    assert ("approved", "approved by siddhi") in [(s, m.split(":")[0]) for s, m in steps]  # history kept
    assert claim(client, rid).status_code == 409          # the remediator can't start it any more


def test_a_running_remediation_cannot_be_rejected(client, incident_id):
    rid = approved(client, incident_id)
    claim(client, rid)
    refused = client.post(f"/remediations/{rid}/reject", json={"approver": "siddhi"}, headers=PERSON)
    assert refused.status_code == 409 and "not yet started" in refused.json()["detail"]


def test_the_remediator_cannot_withdraw_an_approval(client, incident_id):
    rid = approved(client, incident_id)
    response = client.post(f"/remediations/{rid}/reject", json={"approver": "siddhi"}, headers=REMEDIATOR)
    assert response.status_code == 401


def test_no_duplicate_in_progress(client, incident_id):
    assert propose(client, incident_id).status_code == 201
    duplicate = propose(client, incident_id)
    assert duplicate.status_code == 409 and "already in progress" in duplicate.json()["detail"]
    assert propose(client, incident_id, action="restart_deployment").status_code == 201


def test_after_it_finished_the_same_fix_can_be_proposed_again(client, incident_id):
    rid = approved(client, incident_id)
    claim(client, rid)
    result(client, rid, outcome="failed")
    assert propose(client, incident_id).status_code == 201


def test_only_active_incidents_get_remediations(client, incident_id):
    client.patch(f"/incidents/{incident_id}", json={"status": "resolved"})
    response = propose(client, incident_id)
    assert response.status_code == 409 and "resolved" in response.json()["detail"]


def test_a_result_is_accepted_only_while_running(client, incident_id):
    rid = approved(client, incident_id)
    assert result(client, rid).status_code == 409


def test_result_details_have_a_size_limit(client, incident_id):
    rid = approved(client, incident_id)
    claim(client, rid)
    body = {"outcome": "succeeded", "summary": "ok", "details": {"x": "y" * 70_000}}
    assert client.post(f"/remediations/{rid}/result", json=body, headers=REMEDIATOR).status_code == 422


@pytest.mark.parametrize("approver", ["", "x", "robert'); DROP TABLE incidents;--", "a" * 101])
def test_approver_names_are_validated(client, incident_id, approver):
    rid = propose(client, incident_id).json()["id"]
    assert approve(client, rid, approver=approver).status_code == 422


def test_an_rca_from_another_incident_is_refused(client, incident_id):
    other = client.post("/incidents", json={"title": "t", "service": "payments", "severity": "sev4"}).json()["id"]
    report = {"method": "rules-v1", "conclusion": "inconclusive", "summary": "s", "report": {}}
    rca_id = client.post(f"/incidents/{other}/rca", json=report, headers=RCA).json()["id"]
    assert propose(client, incident_id, rca_id=rca_id).status_code == 422


# ------------------------------------------------------------------ expiry
def _age(engine, rid: int, column: str, minutes: int) -> None:
    with engine.begin() as conn:
        conn.execute(text(f"UPDATE remediations SET {column} = {column} - make_interval(mins => :m) "
                          "WHERE id = :id"), {"m": minutes, "id": rid})


def test_an_old_approval_expires_instead_of_running(client, engine, incident_id):
    rid = approved(client, incident_id)
    _age(engine, rid, "decided_at", 16)                     # default validity: 15 minutes

    response = claim(client, rid)
    assert response.status_code == 409 and "expired" in response.json()["detail"]
    assert client.get(f"/remediations/{rid}").json()["status"] == "expired"


def test_an_undecided_proposal_expires(client, engine, incident_id):
    rid = propose(client, incident_id).json()["id"]
    _age(engine, rid, "proposed_at", 61)

    assert client.get(f"/remediations/{rid}").json()["status"] == "expired"
    assert approve(client, rid).status_code == 409


def test_a_proposal_expires_when_the_incident_ends(client, incident_id):
    rid = propose(client, incident_id).json()["id"]
    client.patch(f"/incidents/{incident_id}", json={"status": "resolved"})
    detail = client.get(f"/remediations/{rid}").json()
    assert detail["status"] == "expired" and "resolved" in detail["audit"][-1]["message"]


def test_a_run_without_result_is_marked_failed(client, engine, incident_id):
    rid = approved(client, incident_id)
    claim(client, rid)
    _age(engine, rid, "claimed_at", 31)

    detail = client.get(f"/remediations/{rid}").json()
    assert detail["status"] == "failed" and "stopped" in detail["outcome_summary"]


# ------------------------------------------------------------------ listing
def test_lists_filter_by_status_and_target(client, incident_id):
    first = approved(client, incident_id)
    propose(client, incident_id, action="restart_deployment")

    assert [r["id"] for r in client.get("/remediations", params={"status": "approved"}).json()] == [first]
    both = client.get("/remediations", params=[("status", "approved"), ("status", "proposed")]).json()
    assert len(both) == 2
    assert client.get("/remediations", params={"target": "payments"}).json() == []
    assert len(client.get(f"/incidents/{incident_id}/remediations").json()) == 2


def test_unknown_remediation_is_404(client):
    assert client.get("/remediations/999").status_code == 404
    assert approve(client, 999).status_code == 404


# ------------------------------------------------------------------ the audit log is append-only
def test_the_database_refuses_to_change_the_audit_log(client, engine, incident_id):
    propose(client, incident_id)
    for statement in ("UPDATE remediation_audit SET message = 'nothing happened'",
                      "DELETE FROM remediation_audit"):
        with pytest.raises(DBAPIError, match="append-only"):
            with engine.begin() as conn:
                conn.execute(text(statement))
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM remediation_audit")).scalar_one() == 1


def test_metrics_count_remediation_steps(client, incident_id):
    rid = approved(client, incident_id)
    claim(client, rid)
    result(client, rid)
    body = client.get("/metrics").text
    for step in ("proposed", "approved", "running", "dry_run"):
        assert f'incident_remediations_total{{status="{step}"}}' in body
