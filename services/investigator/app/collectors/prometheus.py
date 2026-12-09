"""Metrics from Prometheus: how the service (and its database) behaved over the window.

Each check is one PromQL range query. Instead of hundreds of raw points, the evidence keeps a
few numbers: the average BEFORE the incident started, and the max / last value DURING it.
"Memory 41 % before, up to 98 % during" says much more than either number alone.

The thresholds are the same as the alert rules' (deploy/helm/incidentlens-monitoring/rules),
so "abnormal" here means what it means for the alerts.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.collectors.base import DEPENDENCIES, CollectContext, format_value
from app.evidence import EvidenceDraft, Signal

# The recording rule that maps each pod to the workload that owns it (Milestone 4.6).
POD_SERVICE = "incidentlens:pod_service:info"


@dataclass(frozen=True)
class Stats:
    before_avg: float | None   # average of the baseline (until DETECTION_LEAD_MINUTES before the start)
    during_max: float | None   # highest value from the incident start on
    during_min: float | None
    last: float                # the most recent value
    max_at: datetime | None    # when the highest value was seen


@dataclass(frozen=True)
class MetricCheck:
    kind: str
    title: str
    expr: str
    unit: str
    judge: Callable[[Stats], Signal]
    low_is_bad: bool = False   # judged on its lowest value (e.g. "pods scraped"), so show that


def above(threshold: float) -> Callable[[Stats], Signal]:
    """Abnormal when the value went above `threshold` during the incident."""
    def judge(stats: Stats) -> Signal:
        if stats.during_max is None:
            return "normal"
        return "abnormal" if stats.during_max > threshold else "normal"
    return judge


def went_down(stats: Stats) -> Signal:
    """For up-style checks (1 = up) whose gaps are filled with 0 (_zero_when_gone).

    Abnormal when it was up at some point in the window and went below 1 during the incident.
    0 for the WHOLE window means "never seen", not "down": e.g. an exporter added later
    (postgres had none before 2026-12-07). That is 'info', never a reason to blame it.
    """
    was_up = max((v for v in (stats.before_avg, stats.during_max, stats.last) if v is not None), default=0) >= 1
    if not was_up:
        return "info"
    return "abnormal" if stats.during_min is not None and stats.during_min < 1 else "normal"


def below(threshold: float) -> Callable[[Stats], Signal]:
    """Abnormal when the value went below `threshold` during the incident."""
    def judge(stats: Stats) -> Signal:
        if stats.during_min is None:
            return "normal"
        return "abnormal" if stats.during_min < threshold else "normal"
    return judge


def traffic_stopped(stats: Stats) -> Signal:
    """Requests dropped to ~zero although there was traffic before: something is in the way."""
    if stats.before_avg and stats.before_avg > 0.05 and stats.during_min is not None and stats.during_min < 0.01:
        return "abnormal"
    return "info"


def _zero_when_gone(expr: str) -> str:
    """`expr`, or 0 at moments it has no data while Prometheus was scraping other targets.

    When a pod goes away, its series don't drop to 0: they STOP. A restarting database pod
    takes its exporter with it, so pg_up has a gap, not a 0, and a gap is invisible in a
    min/avg. `0 * max(up)` exists only while Prometheus was scraping something, so a gap
    caused by Prometheus itself being off (cluster stopped, PC asleep) stays a gap.
    """
    return f"({expr}) or on () (0 * max(up))"


def _per_service(expr_by_pod: str, service: str) -> str:
    """Sum a per-pod expression over the pods that belong to `service`."""
    return (
        f"sum(sum by (namespace, pod) ({expr_by_pod}) "
        f"* on (namespace, pod) group_left () {POD_SERVICE}{{service=\"{service}\"}})"
    )


def service_checks(service: str, namespace: str) -> list[MetricCheck]:
    """The checks for one IncidentLens service."""
    sel = f'namespace="{namespace}", service="{service}"'
    pods = f'namespace="{namespace}", container!=""'
    return [
        MetricCheck("metric.scrape_up", f"{service}: Prometheus can scrape it",
                    _zero_when_gone(f"sum(up{{{sel}}})"), "count", went_down, low_is_bad=True),
        MetricCheck("metric.request_rate", f"{service}: requests per second",
                    f"sum(rate(http_requests_total{{{sel}}}[5m]))", "req/s", traffic_stopped),
        MetricCheck("metric.error_ratio", f"{service}: share of requests failing (5xx)",
                    f'sum(rate(http_requests_total{{{sel}, status=~"5.."}}[5m])) '
                    f"/ sum(rate(http_requests_total{{{sel}}}[5m]))",
                    "ratio", above(0.05)),
        MetricCheck("metric.latency_p95", f"{service}: P95 latency",
                    f"histogram_quantile(0.95, sum by (le) "
                    f"(rate(http_request_duration_seconds_bucket{{{sel}}}[5m])))",
                    "seconds", above(0.5)),
        MetricCheck("metric.cpu_vs_limit", f"{service}: CPU used, as a share of its limit",
                    _per_service(f"rate(container_cpu_usage_seconds_total{{{pods}}}[5m])", service)
                    + " / "
                    + _per_service(f'kube_pod_container_resource_limits{{namespace="{namespace}", resource="cpu"}}', service),
                    "ratio", above(0.9)),
        MetricCheck("metric.cpu_throttling", f"{service}: share of CPU periods throttled",
                    _per_service(f"rate(container_cpu_cfs_throttled_periods_total{{{pods}}}[5m])", service)
                    + " / "
                    + _per_service(f"rate(container_cpu_cfs_periods_total{{{pods}}}[5m])", service),
                    "ratio", above(0.5)),
        MetricCheck("metric.memory_vs_limit", f"{service}: memory used, as a share of its limit",
                    _per_service(f"container_memory_working_set_bytes{{{pods}}}", service)
                    + " / "
                    + _per_service(f'kube_pod_container_resource_limits{{namespace="{namespace}", resource="memory"}}', service),
                    "ratio", above(0.9)),
        MetricCheck("metric.restarts", f"{service}: container restarts (per 5 min)",
                    _per_service(f'increase(kube_pod_container_status_restarts_total{{namespace="{namespace}"}}[5m])', service),
                    "count", above(0.5)),
    ]


def postgres_checks() -> list[MetricCheck]:
    """The database's own health (for postgres, and for the services that use it)."""
    return [
        MetricCheck("metric.postgres_up", "postgres: the exporter can log in (pg_up)",
                    _zero_when_gone("max(pg_up)"), "count", went_down, low_is_bad=True),
        MetricCheck("metric.postgres_connections", "postgres: connections in use, as a share of max_connections",
                    "sum(pg_stat_database_numbackends) / max(pg_settings_max_connections)",
                    "ratio", above(0.8)),
    ]


def checks_for(service: str, namespace: str) -> list[MetricCheck]:
    checks = service_checks(service, namespace)
    if service == "postgres" or "postgres" in DEPENDENCIES.get(service, []):
        checks += postgres_checks()
    return checks


def summarize(values: list[list], problem_began: datetime) -> Stats | None:
    """Reduce [[unix_time, "value"], ...] to the few numbers worth keeping."""
    points = [(float(t), float(v)) for t, v in values if v not in ("NaN", "+Inf", "-Inf")]
    if not points:
        return None
    split = problem_began.timestamp()
    before = [v for t, v in points if t < split]
    during = [(t, v) for t, v in points if t >= split]
    max_point = max(during, key=lambda p: p[1]) if during else None
    return Stats(
        before_avg=sum(before) / len(before) if before else None,
        during_max=max_point[1] if max_point else None,
        during_min=min(v for _, v in during) if during else None,
        last=points[-1][1],
        max_at=datetime.fromtimestamp(max_point[0], tz=timezone.utc) if max_point else None,
    )


def _describe(check: MetricCheck, stats: Stats) -> str:
    parts = []
    if stats.before_avg is not None:
        parts.append(f"baseline {format_value(stats.before_avg, check.unit)} on average")
    if check.low_is_bad and stats.during_min is not None:
        parts.append(f"around the incident down to {format_value(stats.during_min, check.unit)}")
    elif stats.during_max is not None:
        parts.append(f"around the incident up to {format_value(stats.during_max, check.unit)}")
    parts.append(f"now {format_value(stats.last, check.unit)}")
    return f"{check.title}: " + ", ".join(parts) + "."


async def collect(ctx: CollectContext) -> list[EvidenceDraft]:
    window_seconds = (ctx.window.end - ctx.window.start).total_seconds()
    # About 60 points per series: enough to see a trend, small enough to keep.
    step = max(30, int(window_seconds // 60))
    # The baseline ends a little before the incident start: the alert came after the problem began.
    problem_began = ctx.incident_started - timedelta(minutes=ctx.settings.detection_lead_minutes)
    drafts: list[EvidenceDraft] = []
    for check in checks_for(ctx.service, ctx.namespace):
        response = await ctx.http.get(
            f"{ctx.settings.prometheus_url}/api/v1/query_range",
            params={
                "query": check.expr,
                "start": ctx.window.start.timestamp(),
                "end": ctx.window.end.timestamp(),
                "step": step,
            },
        )
        response.raise_for_status()
        result = response.json()["data"]["result"]
        if not result:
            continue  # this service has no such metric (e.g. postgres has no HTTP metrics)
        stats = summarize(result[0]["values"], problem_began)
        if stats is None:
            continue
        drafts.append(EvidenceDraft(
            source="prometheus",
            kind=check.kind,
            title=check.title,
            summary=_describe(check, stats),
            signal=check.judge(stats),
            query=check.expr,
            data={
                "unit": check.unit,
                "before_avg": stats.before_avg,
                "during_max": stats.during_max,
                "during_min": stats.during_min,
                "last": stats.last,
                "max_at": stats.max_at.isoformat() if stats.max_at else None,
                "step_seconds": step,
            },
        ))
    return drafts
