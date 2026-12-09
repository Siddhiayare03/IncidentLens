"""The rule catalogue: each rule fires on its typical evidence, and stays quiet otherwise.

Bundles are built by hand here (Builder), so each test shows exactly the facts it depends on.
"""

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import pytest

from app.evidence import CollectorError, Evidence, EvidenceBundle, TimeWindow
from app.rules import ACCEPT, RULES, RULES_BY_CAUSE, EvidenceView, confidence, rules_for
from tests.fakes import INCIDENT_ID

SOURCES = {"incident": "incident", "k8s": "kubernetes", "metric": "prometheus",
           "logs": "loki", "traces": "tempo"}


class Builder:
    """Build an evidence bundle one item at a time. Each method returns the new item's ID."""

    def __init__(self, service: str = "payments") -> None:
        self.service = service
        self.items: list[Evidence] = []
        self.errors: list[CollectorError] = []

    def add(self, kind: str, signal: str = "abnormal", **data: Any) -> str:
        item_id = f"E{len(self.items) + 1}"
        self.items.append(Evidence(id=item_id, source=SOURCES[kind.split(".")[0]], kind=kind,
                                   title=kind, summary=f"{kind} is {signal}", signal=signal,
                                   query="q", data=data))
        return item_id

    def incident(self, *alerts: str, status: str = "open") -> str:
        """The incident; its alerts started one minute apart, in the order given."""
        return self.add("incident.summary", "info", status=status,
                        alerts=[{"alertname": f"IncidentLens{a}", "status": "firing",
                                 "starts_at": f"2026-12-09T10:0{i}:00+00:00"}
                                for i, a in enumerate(alerts)])

    def pods(self, signal: str = "abnormal", **container: Any) -> str:
        return self.add("k8s.pods", signal,
                        pods=[{"pod": "p-1", "containers": [{"container": "app", **container}]}])

    def workload(self, signal: str = "abnormal") -> str:
        return self.add("k8s.workload", signal, desired=1)

    def events(self, *events: tuple[str, str, str]) -> str:
        return self.add("k8s.events", "abnormal" if events else "normal",
                        events=[{"type": t, "reason": r, "message": m} for t, r, m in events])

    def rollout(self, *changes: str, in_window: bool = True) -> str:
        """A new version (revision 2) with these changes, inside the window or before it."""
        return self.add("k8s.rollouts", "abnormal" if in_window else "normal",
                        history=[{"revision": 2, "created_in_window": in_window}],
                        rollouts_in_window=[{"revision": 2, "changes": list(changes)}] if in_window else [],
                        changes_in_window=list(changes) if in_window else [])

    def logs(self, *templates: str, signal: str = "abnormal") -> str:
        return self.add("logs.errors", signal, top=[{"template": t, "count": 3} for t in templates])

    def metric(self, name: str, signal: str = "abnormal", **data: Any) -> str:
        return self.add(f"metric.{name}", signal, **data)

    def fail(self, collector: str) -> None:
        self.errors.append(CollectorError(collector=collector, message="503"))

    def bundle(self) -> EvidenceBundle:
        now = datetime(2026, 12, 9, 10, 20, tzinfo=timezone.utc)
        return EvidenceBundle(incident_id=UUID(INCIDENT_ID), service=self.service,
                              window=TimeWindow(start=now, end=now), collected_at=now,
                              evidence=self.items, errors=self.errors)

    def view(self) -> EvidenceView:
        return EvidenceView(self.bundle())


def detect(cause: str, b: Builder) -> list[str]:
    return RULES_BY_CAUSE[cause].detect(b.view())


# ------------------------------------------------------------------ one win, one miss per rule
def test_bad_image_fires_on_image_pull_backoff():
    b = Builder("orders")
    pods = b.pods(waiting="ImagePullBackOff")
    assert detect("bad_image", b) == [pods]


def test_bad_image_fires_on_pull_events_after_the_pod_is_gone():
    b = Builder("orders")
    b.pods("normal")
    events = b.events(("Warning", "Failed", "Failed to pull image \"orders:nope\": not found"))
    assert detect("bad_image", b) == [events]


def test_bad_image_quiet_for_a_crash_loop():
    b = Builder("orders")
    b.pods(waiting="CrashLoopBackOff")
    b.events(("Warning", "BackOff", "Back-off restarting failed container"))
    assert detect("bad_image", b) == []


def test_bad_config_fires_on_env_change_and_a_pod_that_cannot_start():
    b = Builder("orders")
    rollout = b.rollout("orders: env DATABASE_HOST postgres.incidentlens.svc -> postgress")
    pods = b.pods(waiting="CrashLoopBackOff")
    workload = b.workload()
    assert detect("bad_config", b) == [rollout, pods, workload]


def test_bad_config_fires_on_a_missing_secret():
    b = Builder("orders")
    pods = b.pods(waiting="CreateContainerConfigError")
    assert detect("bad_config", b) == [pods]


def test_bad_config_quiet_when_the_new_version_runs_fine():
    b = Builder("orders")
    b.rollout("orders: env LOG_LEVEL INFO -> DEBUG")
    b.pods("normal")
    b.workload("normal")
    assert detect("bad_config", b) == []


def test_bad_config_ignores_chaos_switches():
    b = Builder()
    b.rollout("payments: env CHAOS_MEMORY_LEAK_MB_PER_MIN added (30)")
    b.pods(waiting="CrashLoopBackOff")
    assert detect("bad_config", b) == []


def test_oom_fires_on_an_oom_killed_container():
    b = Builder()
    pods = b.pods("abnormal", last_terminated={"reason": "OOMKilled", "exit_code": 137, "in_window": True})
    assert detect("oom", b) == [pods]


def test_oom_fires_on_memory_and_restarts_when_the_pod_was_replaced():
    b = Builder()
    b.pods("normal")
    memory, restarts = b.metric("memory_vs_limit"), b.metric("restarts")
    assert detect("oom", b) == [memory, restarts]


def test_oom_quiet_for_an_old_kill_and_normal_memory():
    b = Builder()
    b.pods("normal", last_terminated={"reason": "OOMKilled", "exit_code": 137, "in_window": False})
    b.metric("memory_vs_limit", "normal")
    b.metric("restarts")
    assert detect("oom", b) == []


def test_cpu_fires_on_throttling():
    b = Builder()
    throttled = b.metric("cpu_throttling")
    assert detect("cpu_saturation", b) == [throttled]


def test_cpu_quiet_and_ruled_out_when_cpu_is_normal():
    b = Builder()
    ids = [b.metric("cpu_throttling", "normal"), b.metric("cpu_vs_limit", "normal")]
    assert detect("cpu_saturation", b) == []
    assert RULES_BY_CAUSE["cpu_saturation"].contradict(b.view()) == ids


def test_traffic_spike_fires_at_three_times_the_usual_rate():
    b = Builder()
    rate = b.metric("request_rate", "normal", before_avg=2.0, during_max=7.0)
    assert detect("traffic_spike", b) == [rate]


def test_traffic_spike_quiet_for_steady_or_tiny_traffic():
    steady, tiny = Builder(), Builder()
    steady.metric("request_rate", "normal", before_avg=2.0, during_max=2.5)
    tiny.metric("request_rate", "normal", before_avg=0.01, during_max=0.5)
    assert detect("traffic_spike", steady) == []
    assert detect("traffic_spike", tiny) == []


def test_db_connections_fires_on_the_metric_or_the_error_message():
    by_metric, by_logs = Builder("postgres"), Builder("orders")
    metric = by_metric.metric("postgres_connections")
    logs = by_logs.logs("FATAL: remaining connection slots are reserved for roles with privileges")
    assert detect("db_connections_exhausted", by_metric) == [metric]
    assert detect("db_connections_exhausted", by_logs) == [logs]


def test_db_connections_quiet_at_normal_use():
    b = Builder("postgres")
    b.metric("postgres_connections", "normal")
    assert detect("db_connections_exhausted", b) == []


def test_db_down_fires_when_the_exporter_cannot_log_in():
    b = Builder("orders")
    up = b.metric("postgres_up")
    assert detect("db_down", b) == [up]


def test_db_down_quiet_when_postgres_answers():
    b = Builder("orders")
    b.metric("postgres_up", "normal")
    assert detect("db_down", b) == []


def test_database_rules_only_apply_to_services_that_use_it():
    assert "db_down" in {r.cause for r in rules_for("orders")}
    assert "db_down" in {r.cause for r in rules_for("postgres")}
    assert "db_down" not in {r.cause for r in rules_for("payments")}


def test_dependency_unreachable_fires_on_connection_errors():
    b = Builder("orders")
    logs = b.logs("could not translate host name \"postgress\" to address")
    assert detect("dependency_unreachable", b) == [logs]


def test_dependency_unreachable_quiet_for_other_errors():
    b = Builder("orders")
    b.logs("POST /orders 500 <n>ms", "KeyError: 'sku'")
    assert detect("dependency_unreachable", b) == []


def test_chaos_fires_on_a_chaos_setting_or_its_log_line():
    by_rollout, by_logs = Builder(), Builder()
    rollout = by_rollout.rollout("payments: env CHAOS_LATENCY_MS added (800)")
    logs = by_logs.logs("CHAOS EXPERIMENT ACTIVE: latency <n> ms", signal="info")
    assert detect("chaos_experiment", by_rollout) == [rollout]
    assert detect("chaos_experiment", by_logs) == [logs]


def test_chaos_quiet_for_a_normal_rollout():
    b = Builder()
    b.rollout("payments: image payments:sha-1 -> payments:sha-2")
    assert detect("chaos_experiment", b) == []


def test_recent_change_fires_on_a_rollout_inside_the_window():
    b = Builder()
    rollout = b.rollout("payments: image payments:sha-1 -> payments:sha-2")
    assert detect("recent_change", b) == [rollout]


def test_recent_change_quiet_for_an_old_rollout_or_only_chaos_switches():
    old, chaos = Builder(), Builder()
    old.rollout("payments: image a -> b", in_window=False)
    chaos.rollout("payments: env CHAOS_ERROR_RATE added (0.5)")
    assert detect("recent_change", old) == []
    assert detect("recent_change", chaos) == []


def test_every_rule_has_a_test_above():
    tested = {"bad_image", "bad_config", "oom", "cpu_saturation", "traffic_spike",
              "db_connections_exhausted", "db_down", "dependency_unreachable",
              "chaos_experiment", "recent_change"}
    assert {r.cause for r in RULES} == tested


# ------------------------------------------------------------------ confidence arithmetic
def test_confidence_adds_support_and_subtracts_contradictions():
    rule = RULES_BY_CAUSE["oom"]  # base 0.70
    assert confidence(rule, [], [], set()) == 0.70
    assert confidence(rule, ["E2", "E3"], [], set()) == 0.90
    assert confidence(rule, ["E2", "E3", "E4", "E5"], [], set()) == 0.95  # 3 at most, then capped
    assert confidence(rule, [], ["E7"], set()) == 0.45


def test_confidence_is_capped_below_accept_when_a_needed_source_is_missing():
    rule = RULES_BY_CAUSE["oom"]
    capped = confidence(rule, ["E2", "E3"], [], {"prometheus"})
    assert capped == 0.55 < ACCEPT
    assert confidence(rule, ["E2", "E3"], [], {"tempo"}) == 0.90  # a source oom doesn't use


@pytest.mark.parametrize("rule", RULES, ids=lambda r: r.cause)
def test_rule_catalogue_is_well_formed(rule):
    assert 0 < rule.base < ACCEPT + 0.15
    assert rule.sources <= {"kubernetes", "prometheus", "loki", "tempo"}
    assert rule.runbook


# ------------------------------------------------------------------ lessons from real incidents
def test_healthy_pods_now_do_not_contradict_a_resolved_incident():
    active, resolved = Builder("orders"), Builder("orders")
    active.incident("ImagePullFailure")
    resolved.incident("ImagePullFailure", status="resolved")
    pods_active = active.pods("normal")
    resolved.pods("normal")

    assert RULES_BY_CAUSE["bad_image"].contradict(active.view()) == [pods_active]
    assert RULES_BY_CAUSE["bad_image"].contradict(resolved.view()) == []


def test_bad_config_is_found_after_recovery_from_the_rollout_and_the_alert():
    b = Builder("orders")
    incident = b.incident("RolloutStuck", status="resolved")
    rollout = b.rollout("orders: env DATABASE_HOST postgres.incidentlens.svc -> postgress")
    b.pods("normal")
    b.workload("normal")
    assert detect("bad_config", b) == [rollout, incident]


def test_warning_only_logs_are_not_an_unreachable_dependency():
    # The migration step retries until DNS works after a cluster start: warnings, by design.
    b = Builder("orders")
    b.logs("WARNING [app.migrate] Database not reachable yet: failed to resolve host 'postgres'",
           signal="info")
    assert detect("dependency_unreachable", b) == []


def test_dependency_logs_are_read_too():
    b = Builder("orders")
    b.logs("GET /orders 500 <n>ms")
    postgres_logs = b.logs("FATAL: remaining connection slots are reserved")
    assert detect("db_connections_exhausted", b) == [postgres_logs]


def test_only_the_opening_alert_triggers_a_cause_by_itself():
    opened, joined_later = Builder(), Builder()
    incident = opened.incident("OOMKilled", "HighLatency", status="resolved")
    joined_later.incident("LatencyBudgetSlowBurn", "OOMKilled", status="resolved")

    assert detect("oom", opened) == [incident]
    assert detect("oom", joined_later) == []


def test_background_noise_is_not_a_traffic_spike():
    # Real case (2026-12-07): 0.11 -> 0.35 req/s is 3x, but only the traffic generator's noise.
    b = Builder("orders")
    b.metric("request_rate", "normal", before_avg=0.11, during_max=0.35)
    assert detect("traffic_spike", b) == []
