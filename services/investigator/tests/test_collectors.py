"""Each collector on its own, against the fake world."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx2 as httpx
import pytest

from app.collectors import kubernetes, loki, prometheus, tempo
from app.collectors.base import format_value, message_template
from app.collectors.incident import describe_incident, investigation_window
from tests.conftest import run
from tests.fakes import NOW, STARTED, iso, replicaset, series, ts


def by_kind(drafts, kind):
    matches = [d for d in drafts if d.kind == kind]
    assert len(matches) == 1, f"expected one {kind}, got {len(matches)}"
    return matches[0]


# ---------------------------------------------------------------- incident and window
def test_window_starts_before_the_incident(world, settings):
    window = investigation_window(world.incident, settings, NOW)
    assert window.start == STARTED - timedelta(minutes=30)
    assert window.end == NOW


def test_window_ends_after_resolution(world, settings):
    resolved = STARTED + timedelta(minutes=2)
    window = investigation_window({**world.incident, "resolved_at": resolved.isoformat()}, settings, NOW)
    assert window.end == resolved + timedelta(minutes=10)


def test_window_is_capped(world, settings):
    later = STARTED + timedelta(days=2)
    window = investigation_window(world.incident, settings, later)
    assert window.end - window.start == timedelta(hours=settings.max_window_hours)


def test_window_with_a_future_start_falls_back_to_recent(world, settings):
    future = (NOW + timedelta(hours=1)).isoformat()
    window = investigation_window({**world.incident, "started_at": future}, settings, NOW)
    assert window.end == NOW and window.start == NOW - timedelta(minutes=30)


def test_incident_evidence_lists_the_alerts(world, settings):
    draft = describe_incident(world.incident, settings)
    assert draft.signal == "info"
    assert "IncidentLensOOMKilled (firing)" in draft.summary


# ---------------------------------------------------------------- prometheus
def test_summarize_splits_before_and_during():
    stats = prometheus.summarize([[ts(9, 40), "1"], [ts(9, 50), "3"], [ts(10, 10), "9"], [ts(10, 15), "5"]], STARTED)
    assert stats.before_avg == 2
    assert stats.during_max == 9 and stats.during_min == 5 and stats.last == 5
    assert stats.max_at == datetime(2026, 12, 9, 10, 10, tzinfo=timezone.utc)


def test_summarize_ignores_nan_and_empty():
    assert prometheus.summarize([[ts(10, 10), "NaN"]], STARTED) is None


def test_memory_near_limit_is_abnormal(make_ctx):
    drafts = run(prometheus.collect(make_ctx()))
    memory = by_kind(drafts, "metric.memory_vs_limit")
    assert memory.signal == "abnormal"
    assert "41.0 %" in memory.summary and "99.0 %" in memory.summary


def test_no_errors_is_normal_and_missing_metrics_are_skipped(make_ctx):
    drafts = run(prometheus.collect(make_ctx()))
    assert by_kind(drafts, "metric.error_ratio").signal == "normal"
    kinds = {d.kind for d in drafts}
    assert "metric.cpu_throttling" not in kinds          # the fake has no data for it
    assert "metric.postgres_connections" not in kinds    # payments doesn't use postgres


def test_orders_also_checks_its_database():
    kinds = {c.kind for c in prometheus.checks_for("orders", "incidentlens")}
    assert {"metric.postgres_up", "metric.postgres_connections"} <= kinds


def test_queries_join_pods_to_their_service():
    memory = next(c for c in prometheus.checks_for("payments", "incidentlens") if c.kind == "metric.memory_vs_limit")
    assert 'incidentlens:pod_service:info{service="payments"}' in memory.expr


def test_low_is_bad_checks_show_their_minimum(make_ctx, world):
    world.prometheus = {"sum(up{": prometheus_series_down()}
    scrape = by_kind(run(prometheus.collect(make_ctx())), "metric.scrape_up")
    assert scrape.signal == "abnormal"
    assert "down to 0" in scrape.summary


def prometheus_series_down():
    from tests.fakes import series
    return series((ts(9, 50), 1), (ts(10, 8), 0), (ts(10, 15), 1))


def test_errors_and_warnings_are_separate_queries(make_ctx, world):
    run(loki.collect(make_ctx()))
    queries = [r.url.params["query"] for r in world.requests if "loki" in r.url.host]
    assert len(queries) == 2
    assert "!~" in queries[1]   # warnings that are also errors are only counted once


def test_traffic_stopped_is_abnormal():
    stats = prometheus.Stats(before_avg=0.3, during_max=0.3, during_min=0.0, last=0.0, max_at=None)
    assert prometheus.traffic_stopped(stats) == "abnormal"
    quiet = prometheus.Stats(before_avg=0.0, during_max=0.0, during_min=0.0, last=0.0, max_at=None)
    assert prometheus.traffic_stopped(quiet) == "info"


# ---------------------------------------------------------------- loki
@pytest.mark.parametrize("line, expected", [
    ('{"level": "ERROR", "message": "boom"}', ("ERROR", "boom")),
    ('{"level": "WARNING", "logger": "app.chaos", "message": "CHAOS ACTIVE"}', ("WARNING", "CHAOS ACTIVE")),
    ('{"level": "WARNING", "logger": "app.access", "message": "GET /x 404", "status": 404}', None),
    ('{"level": "ERROR", "logger": "app.access", "message": "GET /x 500", "status": 500}', ("ERROR", "GET /x 500")),
    ('{"level": "INFO", "message": "error budget looks fine"}', None),
    ('{"level": "WARNING", "logger": "app.routes", "message": "Order 42 not found"}', None),
    ('{"level": "ERROR", "logger": "app.routes", "message": "Order table not found"}', ("ERROR", "Order table not found")),
    ('time=2026 level=WARN msg="Error loading config"', ("WARNING", 'time=2026 level=WARN msg="Error loading config"')),
    ('time=2026 level=info msg="error budget fine"', None),
    ("2026-12-09 FATAL:  remaining connection slots are reserved", ("FATAL", "2026-12-09 FATAL:  remaining connection slots are reserved")),
])
def test_classify_line(line, expected):
    assert loki.classify_line(line) == expected


def test_exception_adds_the_last_traceback_line():
    line = '{"level": "ERROR", "message": "request failed", "exception": "Traceback...\\n  File x\\nTimeoutError: db"}'
    assert loki.classify_line(line) == ("ERROR", "request failed | TimeoutError: db")


def test_logs_are_grouped_by_template(make_ctx):
    drafts = run(loki.collect(make_ctx()))
    logs = drafts[0]
    assert logs.signal == "abnormal"
    assert logs.data["lines"] == 3  # the 404 access line was dropped
    top = logs.data["top"][0]
    assert top["template"] == "POST /payments <n> <n>ms" and top["count"] == 2


def test_only_warnings_is_info(make_ctx, world):
    world.loki_lines = [world.loki_lines[0]]
    assert run(loki.collect(make_ctx()))[0].signal == "info"


def test_no_log_lines_is_normal(make_ctx, world):
    world.loki_lines = []
    logs = run(loki.collect(make_ctx()))[0]
    assert logs.signal == "normal" and logs.data["lines"] == 0


def test_orders_logs_include_postgres(make_ctx):
    drafts = run(loki.collect(make_ctx(service="orders")))
    assert [d.title.split(":")[0] for d in drafts] == ["orders", "postgres"]


# ---------------------------------------------------------------- kubernetes
def test_oom_kill_in_window_is_abnormal(make_ctx):
    pods = by_kind(run(kubernetes.collect(make_ctx())), "k8s.pods")
    assert pods.signal == "abnormal"
    assert "OOMKilled" in pods.summary and "exit code 137" in pods.summary


def test_waiting_image_pull_is_abnormal(make_ctx, world):
    pod = world.kube["/api/v1/namespaces/incidentlens/pods"]["items"][0]
    pod["status"]["containerStatuses"][0].update(
        state={"waiting": {"reason": "ImagePullBackOff", "message": "manifest unknown"}}, lastState={})
    pods = by_kind(run(kubernetes.collect(make_ctx())), "k8s.pods")
    assert pods.signal == "abnormal" and "ImagePullBackOff" in pods.summary


def test_healthy_pods_are_normal(make_ctx, world):
    pod = world.kube["/api/v1/namespaces/incidentlens/pods"]["items"][0]
    pod["status"]["containerStatuses"][0]["lastState"] = {}
    assert by_kind(run(kubernetes.collect(make_ctx())), "k8s.pods").signal == "normal"


def test_stuck_rollout_is_abnormal(make_ctx, world):
    deployment = world.kube["/apis/apps/v1/namespaces/incidentlens/deployments/payments"]
    deployment["status"].update(updatedReplicas=0, unavailableReplicas=1,
                                conditions=[{"type": "Progressing", "status": "False",
                                             "reason": "ProgressDeadlineExceeded"}])
    workload = by_kind(run(kubernetes.collect(make_ctx())), "k8s.workload")
    assert workload.signal == "abnormal"
    assert "rollout stuck" in workload.summary


def test_statefulset_when_there_is_no_deployment(make_ctx, world):
    world.kube["/apis/apps/v1/namespaces/incidentlens/statefulsets/payments"] = \
        world.kube.pop("/apis/apps/v1/namespaces/incidentlens/deployments/payments")
    drafts = run(kubernetes.collect(make_ctx()))
    assert by_kind(drafts, "k8s.workload").data["kind"] == "StatefulSet"
    assert "k8s.rollouts" not in {d.kind for d in drafts}


def test_events_only_for_this_service_and_window(make_ctx):
    events = by_kind(run(kubernetes.collect(make_ctx())), "k8s.events")
    assert events.signal == "abnormal"
    objects = {e["object"] for e in events.data["events"]}
    assert objects == {"Pod/payments-7d9f-abcde"}   # not orders', and not the 08:00 one
    assert events.data["events"][0]["count"] == 2


def test_new_version_in_window_shows_what_changed(make_ctx):
    rollouts = by_kind(run(kubernetes.collect(make_ctx())), "k8s.rollouts")
    assert rollouts.signal == "abnormal"
    changes = rollouts.data["changes_in_window"]
    assert "payments: env CHAOS_MEMORY_LEAK_MB_PER_MIN added (30)" in changes
    # A secret-looking variable is never shown, even when it changed.
    assert all("old" not in c and "new" not in c for c in changes)


def test_image_change_is_described(make_ctx, world):
    world.kube["/apis/apps/v1/namespaces/incidentlens/replicasets"]["items"] = [
        replicaset(1, iso(8, 0), [], image="ghcr.io/x/payments:sha-1"),
        replicaset(2, iso(9, 55), [], image="ghcr.io/x/payments:does-not-exist"),
    ]
    changes = by_kind(run(kubernetes.collect(make_ctx())), "k8s.rollouts").data["changes_in_window"]
    assert changes == ["payments: image ghcr.io/x/payments:sha-1 -> ghcr.io/x/payments:does-not-exist"]


def test_a_bad_version_is_found_even_after_newer_deploys(make_ctx, world):
    # Revision 2 (bad image) was created in the window; revision 3 rolled back to the old
    # template later. Kubernetes re-uses revision 1's ReplicaSet for a rollback: it keeps its
    # old creation time and only gets the new revision number.
    good = replicaset(3, iso(8, 0), [], image="ghcr.io/x/payments:sha-1")
    good["metadata"]["name"] = "payments-rs1"
    world.kube["/apis/apps/v1/namespaces/incidentlens/replicasets"]["items"] = [
        good, replicaset(2, iso(9, 55), [], image="ghcr.io/x/payments:does-not-exist"),
    ]
    rollouts = by_kind(run(kubernetes.collect(make_ctx())), "k8s.rollouts")
    assert rollouts.signal == "abnormal"
    assert rollouts.data["history"][0]["revision"] == 3
    assert [r["revision"] for r in rollouts.data["rollouts_in_window"]] == [2]
    assert rollouts.data["changes_in_window"] == [
        "payments: image ghcr.io/x/payments:sha-1 -> ghcr.io/x/payments:does-not-exist"]


def test_old_rollout_is_normal(make_ctx, world):
    items = world.kube["/apis/apps/v1/namespaces/incidentlens/replicasets"]["items"]
    items[1]["metadata"]["creationTimestamp"] = iso(7, 0)
    assert by_kind(run(kubernetes.collect(make_ctx())), "k8s.rollouts").signal == "normal"


def test_service_account_token_is_read_on_every_request(tmp_path: Path):
    token = tmp_path / "token"
    token.write_text("first")
    auth = kubernetes.ServiceAccountAuth(token)
    request = httpx.Request("GET", "https://kube/api")
    assert next(auth.auth_flow(request)).headers["Authorization"] == "Bearer first"
    token.write_text("rotated\n")
    assert next(auth.auth_flow(request)).headers["Authorization"] == "Bearer rotated"


# ---------------------------------------------------------------- tempo
def test_slow_traces_are_abnormal_slowest_first(make_ctx):
    traces = run(tempo.collect(make_ctx()))[0]
    assert traces.signal == "abnormal"
    assert [t["trace_id"] for t in traces.data["slowest"]] == ["def", "abc"]
    assert "status = error" in traces.query and 'resource.service.name = "payments"' in traces.query


def test_no_traces_is_normal(make_ctx, world):
    world.tempo = {"traces": []}
    assert run(tempo.collect(make_ctx()))[0].signal == "normal"


# ---------------------------------------------------------------- helpers
@pytest.mark.parametrize("text, expected", [
    ("order 3f2a1b4c-0000-4000-8000-000000000001 not found after 512.3ms", "order <id> not found after <n>ms"),
    ("pod payments-7d9f abc   restarted 3 times", "pod payments-<n>d<n>f abc restarted <n> times"),
])
def test_message_template(text, expected):
    assert message_template(text) == expected


@pytest.mark.parametrize("value, unit, expected", [
    (0.4567, "ratio", "45.7 %"), (0.25, "seconds", "250 ms"), (12.0, "seconds", "12.0 s"),
    (134217728, "bytes", "128 MiB"), (1.5, "req/s", "1.50 req/s"), (3, "count", "3"),
])
def test_format_value(value, unit, expected):
    assert format_value(value, unit) == expected


def test_up_checks_turn_a_vanished_series_into_zero():
    # A restarting postgres pod takes its exporter along: pg_up has a gap, not a 0 (2026-12-07).
    checks = {c.kind: c for c in prometheus.checks_for("orders", "incidentlens")}
    for kind in ("metric.scrape_up", "metric.postgres_up"):
        assert checks[kind].expr.endswith(" or on () (0 * max(up))")
    assert "or on ()" not in checks["metric.error_ratio"].expr


@pytest.mark.parametrize("before, during_min, during_max, last, signal", [
    (1.0, 0.0, 1.0, 1.0, "abnormal"),   # up, then gone for a while (restart)
    (1.0, 1.0, 1.0, 1.0, "normal"),     # up all along
    (0.0, 0.0, 0.0, 0.0, "info"),       # never seen in the window: not "down"
    (None, 0.0, 1.0, 1.0, "abnormal"),  # no data before, but came up and dropped again
])
def test_went_down_needs_the_target_to_have_been_up(before, during_min, during_max, last, signal):
    stats = prometheus.Stats(before_avg=before, during_max=during_max, during_min=during_min,
                             last=last, max_at=None)
    assert prometheus.went_down(stats) == signal


def test_the_run_up_to_the_alert_counts_as_part_of_the_problem(make_ctx, world):
    # Real case (OOM drill 2026-12-09): memory hit the limit at 10:04, the pod was killed, the
    # OOMKilled alert fired and opened the incident at 10:06. The climb must not be "baseline".
    world.prometheus["container_memory_working_set_bytes"] = series(
        (ts(9, 40), 0.40), (ts(9, 50), 0.41), (ts(10, 2), 0.80), (ts(10, 4), 0.99), (ts(10, 7), 0.45))
    memory = by_kind(run(prometheus.collect(make_ctx())), "metric.memory_vs_limit")
    assert memory.signal == "abnormal"
    assert memory.data["during_max"] == 0.99
    assert round(memory.data["before_avg"], 3) == 0.405
