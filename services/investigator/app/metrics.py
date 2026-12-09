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

AI second opinion (5.3):
- investigator_llm_calls_total{provider, status}: used | skipped | failed | rejected.
- investigator_llm_tokens_total{provider, direction}: input / output (estimated for the fake).
- investigator_llm_cost_usd_total{provider}: estimated spend (always 0 for the fake).
- investigator_llm_duration_seconds{provider}: one AI call.
- investigator_llm_agreement_total{agreement}: agree | disagree | llm_only | rules_only.
- investigator_llm_removed_claims_total{provider}: claims the guard took out.

Automatic investigation (5.4):
- investigator_auto_investigations_total{result}: stored | failed | gave_up (after the last try).
- investigator_auto_rounds_total{result}: loop rounds, ok | error (incident-manager unreadable).
- investigator_auto_last_round_timestamp_seconds: when the loop last finished a round. If it
  stops moving, the loop is stuck or dead.
- investigator_discord_notifications_total{result}: sent | failed | disabled.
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

LLM_CALLS = Counter(
    "investigator_llm_calls",
    "AI second-opinion steps, by outcome.",
    ["provider", "status"],
)

LLM_TOKENS = Counter(
    "investigator_llm_tokens",
    "Tokens sent to / received from the AI model (estimated for the fake).",
    ["provider", "direction"],
)

LLM_COST = Counter(
    "investigator_llm_cost_usd",
    "Estimated AI spend in US dollars.",
    ["provider"],
)

LLM_DURATION = Histogram(
    "investigator_llm_duration_seconds",
    "Time taken by one AI call, in seconds.",
    ["provider"],
    buckets=(0.01, 0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120),
)

LLM_AGREEMENT = Counter(
    "investigator_llm_agreement",
    "How the AI root cause compared with the rules' one.",
    ["agreement"],
)

LLM_REMOVED_CLAIMS = Counter(
    "investigator_llm_removed_claims",
    "AI claims removed by the guard (no evidence, invented evidence or numbers).",
    ["provider"],
)

AUTO_INVESTIGATIONS = Counter(
    "investigator_auto_investigations",
    "Automatic investigations (5.4), by result: stored, failed (will retry), gave_up.",
    ["result"],
)

AUTO_ROUNDS = Counter(
    "investigator_auto_rounds",
    "Rounds of the automatic-investigation loop: ok, or error (incident-manager unreadable).",
    ["result"],
)

AUTO_LAST_ROUND = Gauge(
    "investigator_auto_last_round_timestamp_seconds",
    "Unix time when the automatic-investigation loop last finished a round.",
)

DISCORD_NOTIFICATIONS = Counter(
    "investigator_discord_notifications",
    "Discord RCA messages: sent, failed (Discord refused or was unreachable), disabled (no URL).",
    ["result"],
)
