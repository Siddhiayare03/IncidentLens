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

from prometheus_client import Counter, Histogram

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
