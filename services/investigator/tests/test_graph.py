"""The investigation workflow (app/graph.py) and POST /investigations.

Whole runs use the fake world (tests/fakes.py: payments OOM-killed after a chaos switch);
decision details use hand-built bundles (tests/test_rules.py's Builder).
"""

import time
from uuid import UUID

import pytest

from app.config import Settings, get_settings
from app.graph import after_collect, after_hypothesize, decide, hypothesize, investigate, report, verify
from app.main import app
from app.rules import rules_for
from tests.conftest import run
from tests.fakes import INCIDENT_ID, NOW, RCA_TOKEN, iso, replicaset, series, ts
from tests.test_rules import Builder

FULL_PATH = ["triage", "collect", "hypothesize", "verify", "decide", "report"]


def investigate_world(world, settings=None):
    http, kube = world.clients()
    return run(investigate(UUID(INCIDENT_ID), settings=settings or Settings(), http=http,
                           kube=kube, now=NOW))


def calm(world):
    """Turn the fake world into one where everything looks healthy."""
    world.incident["alerts"] = []          # opened by hand: no alert to go on
    pods = world.kube["/api/v1/namespaces/incidentlens/pods"]["items"][0]["status"]
    pods["containerStatuses"][0].pop("lastState")
    pods["containerStatuses"][0]["restartCount"] = 0
    world.kube["/api/v1/namespaces/incidentlens/events"]["items"] = []
    world.kube["/apis/apps/v1/namespaces/incidentlens/replicasets"]["items"] = [
        replicaset(2, iso(8, 0), [{"name": "LOG_LEVEL", "value": "INFO"}])]
    world.prometheus["container_memory_working_set_bytes"] = series((ts(9, 40), 0.40), (ts(10, 10), 0.41))
    world.prometheus["kube_pod_container_status_restarts_total"] = series((ts(9, 50), 0), (ts(10, 10), 0))
    world.loki_lines = []
    world.tempo = {"traces": []}


def conclude(b: Builder):
    """hypothesize -> verify -> decide -> report on a hand-built bundle, following the edges."""
    bundle = b.bundle()
    state = {"bundle": bundle, "candidates": [r.cause for r in rules_for(bundle.service)],
             "incident_id": bundle.incident_id, "now": NOW, "started": time.perf_counter()}
    if after_collect(state) == "hypothesize":
        state |= hypothesize(state)
        if after_hypothesize(state) == "verify":
            state |= verify(state)
    state |= decide(state)
    state |= report(state)
    return state["report"]


# ------------------------------------------------------------------ whole runs
def test_oom_incident_is_explained_with_its_trigger():
    from tests.fakes import FakeWorld
    rca, steps = investigate_world(FakeWorld())

    assert steps == FULL_PATH
    assert rca.conclusion == "root_cause"
    assert rca.root_cause.cause == "oom"
    assert rca.root_cause.confidence >= 0.9
    assert [h.cause for h in rca.contributing] == ["chaos_experiment"]
    assert rca.method == "rules-v1"
    assert "oom" in rca.summary and "chaos" in rca.summary.lower()


def test_every_evidence_reference_in_the_report_exists(world):
    rca, _ = investigate_world(world)
    known = {e.id for e in rca.evidence}
    for h in [rca.root_cause, *rca.contributing, *rca.alternatives]:
        assert set(h.triggered_by + h.supporting + h.contradicting) <= known
    for r in rca.ruled_out:
        assert set(r.evidence) <= known


def test_nothing_abnormal_skips_the_rules_and_is_inconclusive(world):
    calm(world)
    rca, steps = investigate_world(world)

    assert steps == ["triage", "collect", "decide", "report"]
    assert rca.conclusion == "inconclusive"
    assert rca.root_cause is None
    assert "no evidence is abnormal" in rca.summary


def test_a_problem_no_rule_knows_is_inconclusive(world):
    calm(world)
    world.prometheus['status=~"5.."'] = series((ts(9, 50), 0.0), (ts(10, 10), 0.4))
    rca, steps = investigate_world(world)

    assert steps == ["triage", "collect", "hypothesize", "decide", "report"]
    assert rca.conclusion == "inconclusive"
    assert "no known cause" in rca.summary


def test_missing_kubernetes_lowers_confidence_to_inconclusive(world):
    world.broken.add("kubernetes")
    rca, steps = investigate_world(world)

    assert steps == FULL_PATH
    assert rca.conclusion == "inconclusive"
    assert rca.missing_sources == ["kubernetes"]
    best = rca.alternatives[0]
    assert best.cause == "oom" and best.confidence == 0.55
    assert "kubernetes" in best.missing_sources
    assert "could not be read" in rca.summary


def test_without_kubernetes_and_prometheus_nothing_is_concluded(world):
    world.broken.update({"kubernetes", "prometheus"})
    rca, _ = investigate_world(world)

    assert rca.conclusion == "inconclusive"
    assert "both Kubernetes and Prometheus" in rca.summary


# ------------------------------------------------------------------ decisions
def test_a_mechanism_beats_a_change():
    b = Builder()
    b.incident("OOMKilled")
    b.rollout("payments: image payments:sha-1 -> payments:sha-2")
    b.pods(last_terminated={"reason": "OOMKilled", "exit_code": 137, "in_window": True})
    b.metric("memory_vs_limit")
    b.metric("error_ratio")
    rca = conclude(b)

    assert rca.root_cause.cause == "oom"
    assert [h.cause for h in rca.contributing] == ["recent_change"]


def test_a_change_is_the_root_cause_when_no_mechanism_is_found():
    b = Builder()
    b.incident("HighLatency")
    rollout = b.rollout("payments: env CHAOS_LATENCY_MS added (800)")
    latency = b.metric("latency_p95")
    b.metric("cpu_throttling", "normal")
    b.metric("cpu_vs_limit", "normal")
    rca = conclude(b)

    assert rca.conclusion == "root_cause"
    assert rca.root_cause.cause == "chaos_experiment"
    assert rca.root_cause.triggered_by == [rollout]
    assert rca.root_cause.supporting == [latency]
    assert "cpu_saturation" in {r.cause for r in rca.ruled_out}


def test_a_change_with_no_symptoms_is_not_blamed():
    b = Builder()
    b.rollout("payments: image payments:sha-1 -> payments:sha-2")
    b.metric("error_ratio", "normal")
    b.metric("latency_p95", "normal")
    rca = conclude(b)

    assert rca.conclusion == "inconclusive"
    assert rca.alternatives[0].cause == "recent_change"
    assert rca.alternatives[0].confidence < 0.6


def test_weak_evidence_names_the_best_candidate():
    b = Builder()
    b.metric("cpu_vs_limit")          # cpu_saturation fires: 0.55 alone
    rca = conclude(b)

    assert rca.conclusion == "inconclusive"
    assert "cpu_saturation" in rca.summary and "55%" in rca.summary


# ------------------------------------------------------------------ HTTP API
@pytest.fixture
def with_token():
    app.dependency_overrides[get_settings] = lambda: Settings(rca_token=RCA_TOKEN)
    yield
    app.dependency_overrides.pop(get_settings, None)


def test_investigation_api_returns_the_report_without_storing_it_by_default(client, world):
    response = client.post("/investigations", json={"incident_id": INCIDENT_ID})

    assert response.status_code == 200
    body = response.json()
    assert body["root_cause"]["cause"] == "oom"
    assert body["stored"] is False
    assert "RCA_TOKEN" in body["store_error"]
    assert world.stored_reports == []


def test_investigation_api_stores_the_report_in_incident_manager(client, world, with_token):
    body = client.post("/investigations", json={"incident_id": INCIDENT_ID}).json()

    assert body["stored"] is True and body["store_error"] is None
    [stored] = world.stored_reports
    assert stored["method"] == "rules-v1"
    assert stored["conclusion"] == "root_cause"
    assert stored["root_cause"] == "oom"
    assert stored["confidence"] == body["root_cause"]["confidence"]
    assert stored["report"]["evidence"][0]["id"] == "E1"


def test_a_rejected_report_is_reported_not_fatal(client, world, with_token):
    world.rca_token = "a-different-token-000000"
    response = client.post("/investigations", json={"incident_id": INCIDENT_ID})

    assert response.status_code == 200
    assert response.json()["stored"] is False
    assert "401" in response.json()["store_error"]


def test_investigation_api_unknown_incident_is_404(client):
    response = client.post("/investigations", json={"incident_id": "99999999-9999-9999-9999-999999999999"})
    assert response.status_code == 404


def test_investigation_api_incident_manager_down_is_502(client, world):
    world.broken.add("incident-manager")
    assert client.post("/investigations", json={"incident_id": INCIDENT_ID}).status_code == 502


def test_investigation_metrics(client):
    client.post("/investigations", json={"incident_id": INCIDENT_ID})
    body = client.get("/metrics").text
    assert 'investigator_investigations_total{conclusion="root_cause"}' in body
    assert "investigator_investigation_duration_seconds_count" in body


def test_the_cause_of_the_opening_alert_comes_first():
    # A stuck rollout (bad config) opened the incident; a load test later added latency alerts
    # to the same incident. Traffic has more support, but the incident is about the rollout.
    b = Builder("orders")
    b.incident("RolloutStuck", "HighLatency", status="resolved")
    b.rollout("orders: env DATABASE_HOST postgres.incidentlens.svc -> postgress")
    b.metric("request_rate", "normal", before_avg=0.35, during_max=16.0)
    b.metric("latency_p95")
    b.metric("cpu_throttling")
    b.metric("cpu_vs_limit")
    rca = conclude(b)

    assert rca.root_cause.cause == "bad_config"
    assert rca.root_cause.explains_opening_alert is True
    spike = next(h for h in rca.alternatives if h.cause == "traffic_spike")
    assert spike.confidence > rca.root_cause.confidence


def test_an_alert_alone_names_a_candidate_but_is_not_enough(world):
    # An old bad-image incident: events expired, the bad ReplicaSet pruned. Only the alert is left.
    calm(world)
    world.incident["alerts"] = [{"alertname": "IncidentLensImagePullFailure", "status": "resolved",
                                 "starts_at": world.incident["started_at"]}]
    world.incident["status"] = "resolved"
    rca, steps = investigate_world(world)

    assert steps == FULL_PATH
    assert rca.conclusion == "inconclusive"
    assert rca.alternatives[0].cause == "bad_image"
    assert rca.alternatives[0].confidence == 0.55
    assert "bad_image" in rca.summary


def test_the_only_write_is_the_report_to_incident_manager(client, world, with_token):
    client.post("/investigations", json={"incident_id": INCIDENT_ID})

    writes = [(r.method, r.url.host, r.url.path) for r in world.requests if r.method != "GET"]
    assert writes == [("POST", "incident-manager", f"/incidents/{INCIDENT_ID}/rca")]
    assert all(r.method == "GET" for r in world.requests if r.url.host == "kube")
