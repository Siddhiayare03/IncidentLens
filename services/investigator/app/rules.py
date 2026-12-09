"""The rule catalogue (method "rules-v1"): known causes, and the evidence that points at each.

Each rule answers three questions about an evidence bundle:
  detect(view)      -> did this cause leave its typical trace? (the evidence that triggers it)
  support(view)     -> which other evidence agrees?
  contradict(view)  -> which evidence points the other way?
and lists the alerts its cause typically raises (`alerts`).

Confidence is simple arithmetic, so anyone can follow it:
  base (how specific the trigger is) + 0.10 per supporting item (at most 3)
  - 0.25 per contradicting item, kept between 0.05 and 0.95.
One of the incident's alerts being one this cause raises counts as a supporting item.
If a source the rule depends on could not be read, confidence is capped at 0.55: below the
0.60 needed to be named a root cause. A rule can't be trusted when half its evidence is missing.
The same cap applies when the only evidence is the alert that opened the incident: the alert
says what Prometheus saw, but nothing else confirms it (e.g. old events already deleted).

Kubernetes shows the CURRENT state of pods and workloads, not the state during the incident.
For an incident that is already resolved, "the pods are healthy now" is expected (that's the
recovery), so it never counts against a cause; the alerts, events, rollout history and
metrics are what's left of the past.

The rules only read the bundle. They never query anything themselves: no evidence, no claim.
"""

import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from app.collectors.base import DEPENDENCIES
from app.evidence import Evidence, EvidenceBundle
from app.report import Tier

ACCEPT = 0.60            # a hypothesis needs this much confidence to be named the root cause
MISSING_SOURCE_CAP = 0.55
# A cause whose only evidence is the alert that opened the incident: plausible, unconfirmed.
ALERT_ONLY_CAP = 0.55
SUPPORT_STEP = 0.10
MAX_SUPPORT = 3
CONTRADICT_STEP = 0.25
ACTIVE_STATUSES = {"open", "acknowledged"}

PULL_WAITING = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName"}
START_WAITING = {"CrashLoopBackOff", "CreateContainerConfigError", "CreateContainerError",
                 "RunContainerError"}
PULL_EVENT = re.compile(r"(?i)(pull|image)")
CHAOS_SETTING = re.compile(r"\bCHAOS_[A-Z_]+")
CHAOS_LOG = re.compile(r"(?i)CHAOS EXPERIMENT ACTIVE")
TOO_MANY_CONNECTIONS = re.compile(
    r"(?i)(too many clients|remaining connection slots|too many connections)")
CONNECTION_TROUBLE = re.compile(
    r"(?i)(connection refused|could not connect|could not translate host|name or service not known|"
    r"failed to resolve host|name resolution|timed out|timeout expired|connection reset|"
    r"server closed the connection|unreachable)")
RUNBOOKS = "docs/runbooks"
LATENCY_ALERTS = frozenset({"HighLatency", "LatencyBudgetFastBurn", "LatencyBudgetSlowBurn"})
ERROR_ALERTS = frozenset({"HighErrorRate", "AvailabilityBudgetFastBurn", "AvailabilityBudgetSlowBurn"})


class EvidenceView:
    """Questions the rules ask about a bundle, answered in one place."""

    def __init__(self, bundle: EvidenceBundle) -> None:
        self.bundle = bundle
        self.service = bundle.service
        self.missing = {error.collector for error in bundle.errors}
        self._by_kind: dict[str, list[Evidence]] = defaultdict(list)
        for item in bundle.evidence:
            self._by_kind[item.kind].append(item)
        incident = self.get("incident.summary")
        self.incident_id = incident.id if incident else None
        data = incident.data if incident else {}
        # Unknown status (no incident evidence): treat as active, the stricter choice.
        self.active = data.get("status", "open") in ACTIVE_STATUSES
        alerts = sorted(data.get("alerts", []), key=lambda a: a.get("starts_at") or "")
        self.alerts = {_short(a.get("alertname", "")) for a in alerts}
        self.opening_alert = _short(alerts[0].get("alertname", "")) if alerts else None

    def get(self, kind: str) -> Evidence | None:
        items = self._by_kind.get(kind)
        return items[0] if items else None

    def with_signal(self, signal: str, *kinds: str) -> list[str]:
        return [e.id for kind in kinds for e in self._by_kind.get(kind, []) if e.signal == signal]

    def abnormal(self, *kinds: str) -> list[str]:
        return self.with_signal("abnormal", *kinds)

    def normal(self, *kinds: str) -> list[str]:
        return self.with_signal("normal", *kinds)

    def normal_now(self, *kinds: str) -> list[str]:
        """Current-state evidence that is normal, counted only while the incident is active."""
        return self.normal(*kinds) if self.active else []

    # ---- the incident's own alerts ----
    def alert(self, *names: str) -> list[str]:
        """The incident evidence ID if one of these alerts is attached to the incident."""
        return [self.incident_id] if self.incident_id and self.alerts & set(names) else []

    def opened_by(self, *names: str) -> list[str]:
        """The incident evidence ID if the incident was OPENED by one of these alerts.

        Only the opening alert can trigger a cause on its own: an incident stays open while
        its alerts fire, so a long one collects alerts from later, unrelated problems.
        """
        return [self.incident_id] if self.incident_id and self.opening_alert in names else []

    # ---- Kubernetes ----
    def containers(self) -> Iterator[dict[str, Any]]:
        pods = self.get("k8s.pods")
        for pod in pods.data.get("pods", []) if pods else []:
            yield from pod.get("containers", [])

    def pods_if(self, test: Callable[[dict[str, Any]], bool]) -> list[str]:
        """The pods evidence ID if any container passes `test`."""
        pods = self.get("k8s.pods")
        return [pods.id] if pods and any(test(c) for c in self.containers()) else []

    def warning_events(self, pattern: re.Pattern[str]) -> list[str]:
        events = self.get("k8s.events")
        if events is None:
            return []
        hit = any(e.get("type") == "Warning" and pattern.search(f"{e.get('reason')} {e.get('message')}")
                  for e in events.data.get("events", []))
        return [events.id] if hit else []

    def rollout_changes(self) -> tuple[str | None, list[str]]:
        """(evidence ID, changes) if new versions were rolled out inside the window."""
        rollouts = self.get("k8s.rollouts")
        if rollouts is None or not rollouts.data.get("rollouts_in_window"):
            return None, []
        return rollouts.id, list(rollouts.data.get("changes_in_window", []))

    # ---- logs (the service's own, and its dependencies') ----
    def logs_matching(self, pattern: re.Pattern[str], errors_only: bool = False) -> list[str]:
        """Log evidence whose most common messages match. errors_only: skip warning-only logs
        (e.g. a start-up step that retries until the network is ready: normal, not a failure)."""
        return [logs.id for logs in self._by_kind.get("logs.errors", [])
                if (not errors_only or logs.signal == "abnormal")
                and any(pattern.search(t.get("template", "")) for t in logs.data.get("top", []))]

    # ---- metrics ----
    def metric(self, kind: str) -> Evidence | None:
        return self.get(kind)


def _short(alertname: str) -> str:
    return alertname.removeprefix("IncidentLens")


@dataclass(frozen=True)
class Rule:
    cause: str
    title: str
    tier: Tier
    base: float
    sources: frozenset[str]          # collectors the rule depends on
    detect: Callable[[EvidenceView], list[str]]
    support: Callable[[EvidenceView], list[str]]
    contradict: Callable[[EvidenceView], list[str]]
    alerts: frozenset[str] = frozenset()   # alerts this cause typically raises (without prefix)
    runbook: str | None = None
    applies: Callable[[str], bool] = field(default=lambda service: True)


def _uses_postgres(service: str) -> bool:
    return service == "postgres" or "postgres" in DEPENDENCIES.get(service, [])


def unique_ids(ids: list[str], exclude: list[str] | None = None) -> list[str]:
    """ids without repeats, in order, leaving out `exclude`."""
    seen, out = set(exclude or []), []
    for item in ids:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _non_chaos(changes: list[str]) -> list[str]:
    return [c for c in changes if not CHAOS_SETTING.search(c)]


def _symptoms(v: EvidenceView) -> list[str]:
    """Signs that users or the service were affected."""
    return v.abnormal("metric.error_ratio", "metric.latency_p95", "metric.restarts",
                      "logs.errors", "traces.problems", "k8s.workload")


# ------------------------------------------------------------------ bad image
def _bad_image_detect(v: EvidenceView) -> list[str]:
    return (v.pods_if(lambda c: c.get("waiting") in PULL_WAITING)
            + v.warning_events(PULL_EVENT) + v.opened_by("ImagePullFailure"))


def _bad_image_support(v: EvidenceView) -> list[str]:
    rollout, changes = v.rollout_changes()
    image_changed = [rollout] if rollout and any(": image " in c for c in changes) else []
    return image_changed + v.abnormal("k8s.workload")


# ------------------------------------------------------------------ bad configuration
def _config_changed(v: EvidenceView) -> str | None:
    rollout, changes = v.rollout_changes()
    settings = [c for c in _non_chaos(changes) if ": env " in c or ": resources " in c]
    return rollout if settings else None


def _cannot_start(c: dict[str, Any]) -> bool:
    last = c.get("last_terminated") or {}
    return (c.get("waiting") in START_WAITING
            or bool(last.get("in_window") and last.get("reason") == "Error"))


def _bad_config_detect(v: EvidenceView) -> list[str]:
    missing_config = v.pods_if(lambda c: c.get("waiting") == "CreateContainerConfigError")
    rollout = _config_changed(v)
    if rollout:
        # The new version failed to start: seen now (pods, workload), or recorded by an alert.
        failing = (v.pods_if(_cannot_start) + v.abnormal("k8s.workload")
                   + v.alert("RolloutStuck", "NoAvailablePods"))
        if failing:
            return missing_config + [rollout] + failing
    return missing_config


def _bad_config_support(v: EvidenceView) -> list[str]:
    return v.abnormal("logs.errors", "k8s.workload")


def _bad_config_contradict(v: EvidenceView) -> list[str]:
    healthy = v.normal_now("k8s.workload", "k8s.pods")
    return healthy if len(healthy) == 2 else []


# ------------------------------------------------------------------ out of memory
def _oom_killed(c: dict[str, Any]) -> bool:
    last = c.get("last_terminated") or {}
    return c.get("terminated") == "OOMKilled" or bool(last.get("in_window") and last.get("reason") == "OOMKilled")


def _oom_detect(v: EvidenceView) -> list[str]:
    killed = v.pods_if(_oom_killed) + v.opened_by("OOMKilled")
    if killed:
        return killed
    memory, restarts = v.abnormal("metric.memory_vs_limit"), v.abnormal("metric.restarts")
    return memory + restarts if memory and restarts else []


def _oom_support(v: EvidenceView) -> list[str]:
    return v.abnormal("metric.memory_vs_limit", "metric.restarts")


# ------------------------------------------------------------------ CPU saturation
def _cpu_detect(v: EvidenceView) -> list[str]:
    return v.abnormal("metric.cpu_throttling", "metric.cpu_vs_limit")


def _cpu_support(v: EvidenceView) -> list[str]:
    return v.abnormal("metric.cpu_throttling", "metric.cpu_vs_limit", "metric.latency_p95")


def _cpu_contradict(v: EvidenceView) -> list[str]:
    return v.normal("metric.cpu_throttling", "metric.cpu_vs_limit")


# ------------------------------------------------------------------ traffic spike
SPIKE_FACTOR = 3.0
# Below this the "spike" is background noise (the traffic generator sends ~0.3 req/s); the
# services start to struggle above ~13 req/s (docs/load-testing.md).
SPIKE_MIN_PEAK = 2.0


def _request_rate(v: EvidenceView) -> tuple[str | None, float | None, float | None]:
    rate = v.metric("metric.request_rate")
    if rate is None:
        return None, None, None
    return rate.id, rate.data.get("before_avg"), rate.data.get("during_max")


def _traffic_detect(v: EvidenceView) -> list[str]:
    rate_id, before, peak = _request_rate(v)
    if before is None or peak is None or before < 0.1:
        return []
    return [rate_id] if peak >= SPIKE_FACTOR * before and peak >= SPIKE_MIN_PEAK else []


def _traffic_support(v: EvidenceView) -> list[str]:
    return v.abnormal("metric.latency_p95", "metric.cpu_vs_limit", "metric.cpu_throttling",
                      "metric.error_ratio")


def _traffic_contradict(v: EvidenceView) -> list[str]:
    rate_id, before, peak = _request_rate(v)
    if before is None or peak is None:
        return []
    return [rate_id] if peak < 1.5 * before else []


# ------------------------------------------------------------------ database
def _db_connections_detect(v: EvidenceView) -> list[str]:
    return v.abnormal("metric.postgres_connections") + v.logs_matching(TOO_MANY_CONNECTIONS)


def _db_connections_support(v: EvidenceView) -> list[str]:
    return v.abnormal("metric.error_ratio", "k8s.workload", "k8s.pods")


def _db_down_detect(v: EvidenceView) -> list[str]:
    down = v.abnormal("metric.postgres_up")
    if not down and v.service == "postgres":
        down = v.abnormal("metric.scrape_up")
    return down


def _db_down_support(v: EvidenceView) -> list[str]:
    return v.logs_matching(CONNECTION_TROUBLE, errors_only=True) + v.abnormal("metric.error_ratio")


# ------------------------------------------------------------------ unreachable dependency
def _dependency_detect(v: EvidenceView) -> list[str]:
    return v.logs_matching(CONNECTION_TROUBLE, errors_only=True)


def _dependency_support(v: EvidenceView) -> list[str]:
    return v.abnormal("metric.error_ratio", "traces.problems")


# ------------------------------------------------------------------ changes
def _chaos_detect(v: EvidenceView) -> list[str]:
    rollout, changes = v.rollout_changes()
    switched = [rollout] if rollout and any(CHAOS_SETTING.search(c) for c in changes) else []
    return switched + v.logs_matching(CHAOS_LOG)


def _symptoms_contradict(v: EvidenceView) -> list[str]:
    """A change with no symptom at all after it is probably not the cause."""
    if _symptoms(v):
        return []
    return v.normal("metric.error_ratio", "metric.latency_p95")


def _recent_change_detect(v: EvidenceView) -> list[str]:
    rollout, changes = v.rollout_changes()
    return [rollout] if rollout and _non_chaos(changes) else []


RULES: tuple[Rule, ...] = (
    Rule("bad_image", "The container image can't be pulled", "mechanism", 0.70,
         frozenset({"kubernetes"}), _bad_image_detect, _bad_image_support,
         lambda v: v.normal_now("k8s.pods"),
         alerts=frozenset({"ImagePullFailure", "RolloutStuck", "NoAvailablePods"}),
         runbook=f"{RUNBOOKS}/incidentlens-image-pull-failure.md"),
    Rule("bad_config", "A configuration change stops the new version from starting", "mechanism",
         0.60, frozenset({"kubernetes"}), _bad_config_detect, _bad_config_support,
         _bad_config_contradict,
         alerts=frozenset({"RolloutStuck", "NoAvailablePods", "ContainerRestarting", "ServiceDown"}),
         runbook=f"{RUNBOOKS}/incidentlens-rollout-stuck.md"),
    Rule("oom", "The container runs out of memory (OOMKilled)", "mechanism", 0.70,
         frozenset({"kubernetes", "prometheus"}), _oom_detect, _oom_support,
         lambda v: v.normal("metric.memory_vs_limit"),
         alerts=frozenset({"OOMKilled", "ContainerRestarting", "MemoryNearLimit"}),
         runbook=f"{RUNBOOKS}/incidentlens-oom-killed.md"),
    Rule("traffic_spike", "More traffic than the service can handle", "mechanism", 0.60,
         frozenset({"prometheus"}), _traffic_detect, _traffic_support, _traffic_contradict,
         # Overload shows as latency, not errors (measured in docs/load-testing.md).
         alerts=LATENCY_ALERTS | {"CPUThrottling"},
         runbook=f"{RUNBOOKS}/incidentlens-high-latency.md"),
    Rule("cpu_saturation", "The service is short of CPU (throttled at its limit)", "mechanism", 0.55,
         frozenset({"prometheus"}), _cpu_detect, _cpu_support, _cpu_contradict,
         alerts=LATENCY_ALERTS | {"CPUThrottling"},
         runbook=f"{RUNBOOKS}/incidentlens-cpu-throttling.md"),
    Rule("db_connections_exhausted", "PostgreSQL is running out of connections", "mechanism", 0.65,
         frozenset({"prometheus"}), _db_connections_detect, _db_connections_support,
         lambda v: v.normal("metric.postgres_connections"),
         alerts=ERROR_ALERTS | {"PostgresConnectionsHigh"},
         runbook=f"{RUNBOOKS}/incidentlens-postgres-connections-high.md", applies=_uses_postgres),
    Rule("db_down", "PostgreSQL is down or refusing logins", "mechanism", 0.65,
         frozenset({"prometheus"}), _db_down_detect, _db_down_support,
         lambda v: v.normal("metric.postgres_up"),
         # orders and incident-manager check the database in /ready: no database, no ready pod.
         alerts=ERROR_ALERTS | {"PostgresDown", "ServiceDown", "NoAvailablePods"},
         runbook=f"{RUNBOOKS}/incidentlens-postgres-down.md", applies=_uses_postgres),
    Rule("dependency_unreachable", "Something the service calls can't be reached", "mechanism", 0.50,
         frozenset({"loki"}), _dependency_detect, _dependency_support, lambda v: [],
         alerts=ERROR_ALERTS,
         runbook=f"{RUNBOOKS}/incidentlens-high-error-rate.md"),
    Rule("chaos_experiment", "A chaos experiment switch is on", "change", 0.65,
         frozenset({"kubernetes"}), _chaos_detect, _symptoms, _symptoms_contradict,
         runbook="docs/chaos.md"),
    Rule("recent_change", "A change rolled out during the incident", "change", 0.50,
         frozenset({"kubernetes"}), _recent_change_detect, _symptoms, _symptoms_contradict,
         runbook=f"{RUNBOOKS}/incidentlens-rollout-stuck.md"),
)

RULES_BY_CAUSE = {rule.cause: rule for rule in RULES}


def rules_for(service: str) -> list[Rule]:
    return [rule for rule in RULES if rule.applies(service)]


def alert_support(rule: Rule, view: EvidenceView) -> list[str]:
    """The incident itself supports a cause when one of its alerts is one this cause raises."""
    return view.alert(*rule.alerts)


def explains_opening_alert(rule: Rule, view: EvidenceView) -> bool:
    """Does this cause explain the alert that opened the incident? The incident is about that one."""
    return view.opening_alert is not None and view.opening_alert in rule.alerts


def confidence(rule: Rule, supporting: list[str], contradicting: list[str],
               missing: set[str], alert_only: bool = False) -> float:
    value = (rule.base + SUPPORT_STEP * min(len(supporting), MAX_SUPPORT)
             - CONTRADICT_STEP * len(contradicting))
    value = min(max(value, 0.05), 0.95)
    if rule.sources & missing:
        value = min(value, MISSING_SOURCE_CAP)
    if alert_only:
        value = min(value, ALERT_ONLY_CAP)
    return round(value, 2)


def explain(rule: Rule, view: EvidenceView, ids: list[str]) -> str:
    """The trigger evidence in words: the rule's claim is exactly what these items say."""
    by_id = {e.id: e for e in view.bundle.evidence}
    facts = " ".join(f"[{i}] {by_id[i].summary}" for i in ids if i in by_id)
    return f"{rule.title}. {facts}"[:1500]
