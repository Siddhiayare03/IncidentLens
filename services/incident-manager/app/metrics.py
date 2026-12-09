"""Prometheus metric definitions for the Incident Manager.

Prometheus scrapes GET /metrics every 30 seconds and stores these numbers over time.
The request metrics are recorded by app/middleware.py.

Request metrics (same in every IncidentLens service):
- http_requests_total{method, route, status}: counts every request.
  Used for request rate and error rate.
- http_request_duration_seconds{method, route}: request durations in buckets.
  Used for P95 / P99 latency.

The "route" label is the route *pattern* (e.g. /incidents/{incident_id}), never the
real path, so each incident ID does not create a new time series (high cardinality).
"""

from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter(
    "http_requests",
    "Total HTTP requests handled.",
    ["method", "route", "status"],
)

LATENCY = Histogram(
    "http_request_duration_seconds",
    "Time taken to handle an HTTP request, in seconds.",
    ["method", "route"],
)

# ---------- Business metrics ----------
INCIDENTS_CREATED = Counter(
    "incidents_created",
    "Incidents opened.",
    ["severity"],
)
INCIDENT_STATUS_CHANGES = Counter(
    "incident_status_changes",
    "Incident status changes, by the new status.",
    ["status"],
)
INCIDENT_TIME_TO_RESOLVE = Histogram(
    "incident_time_to_resolve_seconds",
    "Time from when an incident's problem began to when it was resolved (MTTR samples).",
    ["severity"],
    # 1 min, 5 min, 10 min, 30 min, 1 h, 2 h, 4 h, 12 h, 1 day
    buckets=(60, 300, 600, 1800, 3600, 7200, 14400, 43200, 86400),
)
INCIDENTS_ACTIVE = Gauge(
    "incidents_active",
    "Open or acknowledged incidents right now, by severity (read from the database at scrape time).",
    ["severity"],
)
WEBHOOK_ALERTS = Counter(
    "incident_webhook_alerts",
    "Alerts received from Alertmanager, by what the webhook did with them.",
    ["action"],
)

RCA_REPORTS = Counter(
    "incident_rca_reports",
    "RCA reports stored for incidents, by conclusion (root_cause | inconclusive).",
    ["conclusion"],
)

REMEDIATIONS = Counter(
    "incident_remediations",
    "Remediation steps (C4), by status reached: proposed, approved, rejected, expired, running, "
    "succeeded, failed, refused, dry_run.",
    ["status"],
)
