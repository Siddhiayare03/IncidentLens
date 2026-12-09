"""Prometheus metric definitions for the remediator.

- http_requests_total{method, route, status}, http_request_duration_seconds{method, route}:
  the same request metrics as every IncidentLens service (app/middleware.py).
- remediator_proposals_total{result}: automatic proposals (proposed | duplicate | failed).
- remediator_runs_total{action, outcome}: approved remediations handled
  (succeeded | failed | refused | dry_run | lost: claimed elsewhere or expired).
- remediator_recovery_seconds{action}: time from the action to a healthy workload.
- remediator_rounds_total{result}: loop rounds (ok | error).
- remediator_last_round_timestamp_seconds: when the last round finished (a stuck loop shows).
- remediator_discord_notifications_total{result}: sent | failed | disabled.
"""

from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter("http_requests", "Total HTTP requests handled.", ["method", "route", "status"])
LATENCY = Histogram("http_request_duration_seconds", "Time taken to handle an HTTP request, in seconds.",
                    ["method", "route"])

PROPOSALS = Counter("remediator_proposals", "Automatic remediation proposals, by result.", ["result"])
RUNS = Counter("remediator_runs", "Approved remediations handled, by action and outcome.",
               ["action", "outcome"])
RECOVERY = Histogram("remediator_recovery_seconds", "Time from the action to a healthy workload.",
                     ["action"], buckets=(5, 10, 20, 30, 60, 90, 120, 180, 300, 600))
ROUNDS = Counter("remediator_rounds", "Remediator loop rounds, by result.", ["result"])
LAST_ROUND = Gauge("remediator_last_round_timestamp_seconds", "When the last loop round finished.")
DISCORD_NOTIFICATIONS = Counter("remediator_discord_notifications", "Discord messages, by result.",
                                ["result"])
