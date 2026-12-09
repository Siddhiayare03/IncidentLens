"""Prometheus metric definitions for the investigator.

Request metrics (same in every IncidentLens service), recorded by app/middleware.py:
- http_requests_total{method, route, status}
- http_request_duration_seconds{method, route}

Investigator metrics:
- investigator_collector_duration_seconds{collector}: how long each data source took.
- investigator_collector_errors_total{collector}: sources that could not be read.
  A rising count means investigations are running with missing evidence.
- investigator_evidence_items_total{collector, signal}: evidence collected, by judgement.
- investigator_investigations_total{conclusion}: finished investigations (root_cause | inconclusive).
- investigator_investigation_duration_seconds: one whole investigation, evidence to report.
- investigator_report_store_failures_total: reports incident-manager did not accept.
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

COLLECTOR_DURATION = Histogram(
    "investigator_collector_duration_seconds",
    "Time taken by one evidence collector, in seconds.",
    ["collector"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)

COLLECTOR_ERRORS = Counter(
    "investigator_collector_errors",
    "Evidence collectors that failed (their source could not be read).",
    ["collector"],
)

EVIDENCE_ITEMS = Counter(
    "investigator_evidence_items",
    "Evidence items collected.",
    ["collector", "signal"],
)

INVESTIGATIONS = Counter(
    "investigator_investigations",
    "Finished investigations, by conclusion.",
    ["conclusion"],
)

INVESTIGATION_DURATION = Histogram(
    "investigator_investigation_duration_seconds",
    "Time taken by one whole investigation (evidence, rules, report), in seconds.",
    buckets=(0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)

REPORT_STORE_FAILURES = Counter(
    "investigator_report_store_failures",
    "RCA reports that could not be stored in incident-manager.",
)
