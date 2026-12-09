"""Synthetic evaluation cases (C3): hand-built evidence for what no real incident covers yet.

    python -m app.eval_synthetic        # (re)writes eval/synthetic/*.json

Each case starts from a healthy service (every collector answered, nothing abnormal) and
changes only what its failure would change, in the same shape the collectors produce
(compare eval/snapshots/). Some cases are deliberately hard: two causes at once, a source
that could not be read, or a problem no rule knows, where "inconclusive" is the right answer.

These cases are written by us, knowing the rules, so they show what the rules *can* find,
not how often they will on real incidents. app/evaluate.py reports them separately.
"""

import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.evaluate import EVAL_DIR, Snapshot
from app.evidence import CollectorError, Evidence, EvidenceBundle, TimeWindow

START = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)   # when the first alert fired
IMAGE = "ghcr.io/siddhiayare03/incidentlens-{service}:sha-{sha}"


def _iso(minutes: float) -> str:
    return (START + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


@dataclass
class Metric:
    title: str
    unit: str
    before: float
    peak: float
    now: float
    signal: str = "normal"


def _fmt(value: float, unit: str) -> str:
    return {"ratio": f"{value * 100:.1f} %", "seconds": f"{value * 1000:.0f} ms",
            "req/s": f"{value:.2f} req/s"}.get(unit, f"{value:g}")


@dataclass
class Case:
    """A service's evidence, healthy by default. Methods break one part of it."""
    name: str
    service: str
    description: str
    cause: str
    also_accept: list[str] = field(default_factory=list)
    alerts: list[tuple[str, str]] = field(default_factory=list)   # (alertname, summary)
    status: str = "open"
    metrics: dict[str, Metric] = field(default_factory=dict)
    pods: list[dict[str, Any]] = field(default_factory=list)
    workload: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    logs: list[tuple[str, str, int]] = field(default_factory=list)   # (level, template, count)
    slow_traces: int = 0
    failed: list[str] = field(default_factory=list)   # collectors that could not be read

    def __post_init__(self) -> None:
        s = self.service
        self.metrics = {
            "scrape_up": Metric(f"{s}: Prometheus can scrape it", "count", 1, 1, 1),
            "request_rate": Metric(f"{s}: requests per second", "req/s", 0.33, 0.35, 0.33, "info"),
            "error_ratio": Metric(f"{s}: share of requests failing (5xx)", "ratio", 0.0, 0.0, 0.0),
            "latency_p95": Metric(f"{s}: P95 latency", "seconds", 0.005, 0.006, 0.005),
            "cpu_vs_limit": Metric(f"{s}: CPU used, as a share of its limit", "ratio", 0.02, 0.04, 0.02),
            "cpu_throttling": Metric(f"{s}: share of CPU periods throttled", "ratio", 0.0, 0.01, 0.0),
            "memory_vs_limit": Metric(f"{s}: memory used, as a share of its limit", "ratio", 0.37, 0.39, 0.37),
            "restarts": Metric(f"{s}: container restarts (per 5 min)", "count", 0, 0, 0),
        }
        if s in ("orders", "incident-manager", "postgres"):
            self.metrics["postgres_up"] = Metric(f"{s}: the exporter can log in (pg_up)", "count", 1, 1, 1)
        self.pods = [{"pod": f"{s}-7c9d8f6b5-x2k4p", "phase": "Running", "created": _iso(-600),
                      "containers": [{"image": IMAGE.format(service=s, sha="5e9845c"), "ready": True,
                                      "restarts": 0, "container": s}]}]

    def metric(self, name: str, before: float, peak: float, now: float, signal: str = "abnormal") -> None:
        m = self.metrics[name]
        m.before, m.peak, m.now, m.signal = before, peak, now, signal

    # ---- the bundle, in the collectors' shape
    def bundle(self) -> EvidenceBundle:
        incident_id = uuid.uuid5(uuid.NAMESPACE_URL, f"incidentlens-eval/{self.name}")
        drafts: list[dict[str, Any]] = []

        alerts = [{"alertname": f"IncidentLens{name}", "status": "firing" if self.status == "open" else "resolved",
                   "summary": summary, "starts_at": _iso(i), "ends_at": None}
                  for i, (name, summary) in enumerate(self.alerts)]
        names = ", ".join(f"{a['alertname']} ({a['status']})" for a in alerts) or "none"
        drafts.append(dict(source="incident", kind="incident.summary", signal="info",
                           title=f"Incident: {self.alerts[0][1] if self.alerts else self.service}",
                           summary=f"{self.service} incident, {self.status}, started {_iso(0)}. Alerts: {names}.",
                           query=f"GET http://incident-manager:8004/incidents/{incident_id}",
                           data={"id": str(incident_id), "alerts": alerts, "status": self.status,
                                 "service": self.service, "started_at": _iso(0)}))

        if "kubernetes" not in self.failed:
            drafts += self._kubernetes()
        if "prometheus" not in self.failed:
            for kind, m in self.metrics.items():
                drafts.append(dict(
                    source="prometheus", kind=f"metric.{kind}", signal=m.signal, title=m.title,
                    summary=(f"{m.title}: baseline {_fmt(m.before, m.unit)} on average, around the "
                             f"incident up to {_fmt(m.peak, m.unit)}, now {_fmt(m.now, m.unit)}."),
                    query=f"(synthetic) {kind}",
                    data={"unit": m.unit, "before_avg": m.before, "during_max": m.peak,
                          "during_min": min(m.before, m.now), "last": m.now}))
        if "loki" not in self.failed:
            drafts.append(self._logs())
        if "tempo" not in self.failed:
            drafts.append(dict(
                source="tempo", kind="traces.problems", signal="abnormal" if self.slow_traces else "normal",
                title=f"{self.service}: failed or slow requests (traces)",
                summary=(f"{self.slow_traces} failed or slow (> 500 ms) traces for {self.service} in the window."
                         if self.slow_traces else
                         f"No failed or slow (> 500 ms) traces for {self.service} in the window."),
                query=f'{{ resource.service.name = "{self.service}" && (status = error || duration > 500ms) }}',
                data={"traces": self.slow_traces}))

        evidence = [Evidence(id=f"E{i}", **d) for i, d in enumerate(drafts, start=1)]
        return EvidenceBundle(
            incident_id=incident_id, service=self.service,
            window=TimeWindow(start=START - timedelta(minutes=30), end=START + timedelta(minutes=12)),
            collected_at=START + timedelta(minutes=12), evidence=evidence,
            errors=[CollectorError(collector=c, message="503 Service Unavailable") for c in self.failed])

    def _kubernetes(self) -> list[dict[str, Any]]:
        s = self.service
        workload = self.workload or {"kind": "Deployment", "ready": 1, "desired": 1, "unavailable": 0}
        waiting = [f"{p['pod']}/{c['container']} waiting: {c['waiting']}"
                   for p in self.pods for c in p["containers"] if c.get("waiting")]
        out = [
            dict(source="kubernetes", kind="k8s.workload",
                 signal="abnormal" if workload.get("unavailable") else "normal",
                 title=f"{s}: {workload['kind']} status",
                 summary=(f"{workload['kind']} {s}: {workload['unavailable']} unavailable."
                          if workload.get("unavailable") else f"{workload['kind']} {s}: 1/1 pods ready."),
                 query=f"GET /apis/apps/v1/namespaces/incidentlens/deployments/{s}", data=workload),
            dict(source="kubernetes", kind="k8s.pods", signal="abnormal" if waiting else "normal",
                 title=f"{s}: pods",
                 summary="; ".join(waiting) + "." if waiting else
                 f"{len(self.pods)} pod(s), all containers running, no restarts in the window.",
                 query=f"GET /api/v1/namespaces/incidentlens/pods?labelSelector=app.kubernetes.io/name={s}",
                 data={"pods": self.pods}),
            dict(source="kubernetes", kind="k8s.events", signal="abnormal" if self.events else "normal",
                 title=f"{s}: Kubernetes events",
                 summary=("Warning events: " + "; ".join(f"{e['reason']} on {e['object']}: {e['message']}"
                                                          for e in self.events)
                          if self.events else f"No Kubernetes events for {s} in the window."),
                 query="GET /api/v1/namespaces/incidentlens/events", data={"events": self.events}),
        ]
        if self.changes:
            out.append(dict(
                source="kubernetes", kind="k8s.rollouts", signal="abnormal", title=f"{s}: rollout history",
                summary=f"1 new version(s) created inside the investigation window. revision 12 at {_iso(-5)}: "
                        + "; ".join(self.changes) + ".",
                query=f"GET /apis/apps/v1/namespaces/incidentlens/replicasets?labelSelector=app.kubernetes.io/name={s}",
                data={"history": [{"revision": 12, "created": _iso(-5), "created_in_window": True},
                                  {"revision": 11, "created": _iso(-600), "created_in_window": False}],
                      "rollouts_in_window": [{"revision": 12, "created": _iso(-5), "changes": self.changes}],
                      "changes_in_window": self.changes}))
        else:
            out.append(dict(
                source="kubernetes", kind="k8s.rollouts", signal="normal", title=f"{s}: rollout history",
                summary="No new version created inside the investigation window.",
                query=f"GET /apis/apps/v1/namespaces/incidentlens/replicasets?labelSelector=app.kubernetes.io/name={s}",
                data={"history": [{"revision": 11, "created": _iso(-600), "created_in_window": False}],
                      "rollouts_in_window": [], "changes_in_window": []}))
        return out

    def _logs(self) -> dict[str, Any]:
        s = self.service
        query = f'{{namespace="incidentlens", app="{s}"}} |~ "(?i)(error|fatal|panic|exception|warn)"'
        if not self.logs:
            return dict(source="loki", kind="logs.errors", signal="normal", title=f"{s}: error and warning logs",
                        summary=f"{s} wrote no error or warning lines in the window.", query=query,
                        data={"lines": 0})
        errors = any(level == "ERROR" for level, _, _ in self.logs)
        total = sum(count for _, _, count in self.logs)
        level, template, count = self.logs[0]
        return dict(source="loki", kind="logs.errors", signal="abnormal" if errors else "info",
                    title=f"{s}: error and warning logs",
                    summary=f'{s} wrote {total} error/warning lines. Most common: "{template}" ({count}x, {level}).',
                    query=query,
                    data={"top": [{"level": lv, "template": t, "example": t.replace("<n>", "3"), "count": c}
                                  for lv, t, c in self.logs]})

    def snapshot(self) -> Snapshot:
        return Snapshot(name=self.name, description=self.description, synthetic=True,
                        cause=self.cause, also_accept=self.also_accept, bundle=self.bundle())


# ------------------------------------------------------------------ the cases
def cases() -> list[Case]:
    out = []

    c = Case("cpu-throttled-payments", "payments", "CPU limit too low for the load: throttled, slow, "
             "no errors. (The CPU drill's incident was recorded under the wrong service.)", "cpu_saturation",
             alerts=[("CPUThrottling", "payments is CPU-throttled 55% of the time")])
    c.metric("cpu_throttling", 0.0, 0.55, 0.52)
    c.metric("cpu_vs_limit", 0.30, 0.98, 0.97)
    c.metric("latency_p95", 0.005, 0.42, 0.40)
    out.append(c)

    c = Case("traffic-spike-orders", "orders", "A load test: 45x the usual traffic. CPU saturates too, "
             "but as a consequence; the cause is the traffic. (Hard: two mechanisms fire.)", "traffic_spike",
             alerts=[("LatencyBudgetFastBurn", "orders: latency error budget burning 14x too fast")])
    c.metric("request_rate", 0.33, 15.0, 14.2, "info")
    c.metric("latency_p95", 0.006, 1.8, 1.6)
    c.metric("cpu_vs_limit", 0.03, 0.96, 0.95)
    c.metric("cpu_throttling", 0.0, 0.40, 0.38)
    c.slow_traces = 37
    out.append(c)

    c = Case("bad-config-orders", "orders", "A typo in DATABASE_URL rolled out: the new pods crash at "
             "start. The logs also show a DNS failure, so dependency_unreachable fires too. (Hard.)",
             "bad_config", alerts=[("RolloutStuck", "orders: rollout is stuck")])
    c.changes = ['orders: env DATABASE_URL changed (postgresql://orders@postgress:5432/orders)']
    c.pods.append({"pod": "orders-5f7b9c4d8-q8m2n", "phase": "Running", "created": _iso(-5),
                   "containers": [{"image": IMAGE.format(service="orders", sha="5e9845c"), "ready": False,
                                   "waiting": "CrashLoopBackOff", "restarts": 4, "container": "orders",
                                   "last_terminated": {"reason": "Error", "exit_code": 1, "in_window": True}}]})
    c.workload = {"kind": "Deployment", "ready": 1, "desired": 1, "unavailable": 1}
    c.logs = [("ERROR", 'could not translate host name "postgress" to address: Name or service not known', 12)]
    out.append(c)

    c = Case("dependency-unreachable-orders", "orders", "orders cannot reach payments (connection "
             "refused); the database is fine.", "dependency_unreachable",
             alerts=[("HighErrorRate", "orders is failing 38% of requests")])
    c.metric("error_ratio", 0.0, 0.38, 0.36)
    c.logs = [("ERROR", "payments call failed: [Errno 111] Connection refused", 41)]
    c.slow_traces = 41
    out.append(c)

    c = Case("db-down-orders", "orders", "postgres stopped: orders fails every request. The logs show "
             "connection errors too (dependency_unreachable fires). Real db_down incidents exist but "
             "were never investigated, so they have no frozen evidence.", "db_down",
             alerts=[("ServiceDown", "orders has no available pods"),
                     ("HighErrorRate", "orders is failing 100% of requests")])
    c.metric("postgres_up", 1, 0, 0)
    c.metric("error_ratio", 0.0, 1.0, 1.0)
    c.workload = {"kind": "Deployment", "ready": 0, "desired": 1, "unavailable": 1}
    c.logs = [("ERROR", 'connection to server at "postgres" (<n>.<n>.<n>.<n>), port <n> failed: Connection refused', 60)]
    out.append(c)

    c = Case("bad-release-payments", "payments", "A new image with a bug: errors start right after the "
             "rollout. No known mechanism, so the change itself is the answer.", "recent_change",
             alerts=[("HighErrorRate", "payments is failing 22% of requests")])
    c.changes = ["payments: image ghcr.io/siddhiayare03/incidentlens-payments:sha-5e9845c -> "
                 "ghcr.io/siddhiayare03/incidentlens-payments:sha-7aa01b2"]
    c.metric("error_ratio", 0.0, 0.22, 0.21)
    c.logs = [("ERROR", "KeyError: 'currency'", 30)]
    c.slow_traces = 30
    out.append(c)

    c = Case("latency-switch-payments", "payments", "The CHAOS_LATENCY_MS switch alone (the real "
             "incident 55144bc6 merged four drills and was never investigated).", "chaos_experiment",
             alerts=[("LatencyBudgetFastBurn", "payments: latency error budget burning 13x too fast")])
    c.changes = ["payments: env CHAOS_LATENCY_MS added (800)"]
    c.metric("latency_p95", 0.005, 0.82, 0.81)
    c.logs = [("WARNING", "CHAOS EXPERIMENT ACTIVE: latency <n> ms (CHAOS_* settings, docs/chaos.md)", 4)]
    c.slow_traces = 25
    out.append(c)

    c = Case("false-alarm-orders", "orders", "A latency alert that fired and resolved; nothing in the "
             "evidence is abnormal. The right answer is \"inconclusive\".", "inconclusive",
             alerts=[("HighLatency", "orders P95 latency above 500 ms")], status="resolved")
    out.append(c)

    c = Case("unknown-bug-payments", "payments", "Errors from a code path no rule describes, with no "
             "recent change. Nothing in the catalogue fits: \"inconclusive\" is right.", "inconclusive",
             alerts=[("HighErrorRate", "payments is failing 12% of requests")])
    c.metric("error_ratio", 0.0, 0.12, 0.12)
    c.logs = [("ERROR", "ValueError: invalid literal for int() with base 10: '<n>.<n>'", 18)]
    out.append(c)

    c = Case("oom-kubernetes-unreadable", "payments", "An OOM kill while the Kubernetes API could not be "
             "read. Memory and restarts point to OOM, but the rule needs Kubernetes to confirm: an honest "
             "\"inconclusive\" is expected (scored as a miss).", "oom",
             alerts=[("OOMKilled", "payments was killed for using too much memory")])
    c.metric("memory_vs_limit", 0.37, 1.02, 0.36)
    c.metric("restarts", 0, 1, 0)
    c.failed = ["kubernetes"]
    out.append(c)
    return out


def main(eval_dir: Path = EVAL_DIR) -> int:
    folder = eval_dir / "synthetic"
    folder.mkdir(parents=True, exist_ok=True)
    for case in cases():
        path = folder / f"{case.name}.json"
        path.write_text(case.snapshot().model_dump_json(indent=1) + "\n", encoding="utf-8")
        print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
