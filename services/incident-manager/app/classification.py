"""Severity classification: how bad is an incident? (Milestone 4.3)

A fixed, explainable rule, with no AI. Two questions:
1. What kind of problem does the alert describe?  -> its *category*
     outage    users can't use the service (down, failing requests)
     degraded  users are served, but badly (slow, unstable)
     risk      no user impact yet, but heading there
2. How important is the service?  -> its *tier* (from the SERVICE_TIERS setting)
     tier 1    customer-facing and revenue-critical (orders, payments), and
               postgres, which orders depends on (since 4.5)
     tier 2    everything else

                 tier 1   tier 2
     outage      sev1     sev2
     degraded    sev2     sev3
     risk        sev4     sev4

An incident's severity is the worst (lowest number) of its alerts' severities.
This rule is also the baseline the AI is compared against in Phase 6.
"""

from dataclasses import dataclass

# Our alert rules (deploy/helm/incidentlens-monitoring/rules/), by category.
ALERT_CATEGORIES: dict[str, str] = {
    "IncidentLensServiceDown": "outage",
    "IncidentLensNoAvailablePods": "outage",
    "IncidentLensHighErrorRate": "outage",
    "IncidentLensAvailabilityBudgetFastBurn": "outage",
    "IncidentLensPostgresDown": "outage",            # orders and incident-manager fail too
    "IncidentLensHighLatency": "degraded",
    "IncidentLensLatencyBudgetFastBurn": "degraded",
    "IncidentLensAvailabilityBudgetSlowBurn": "degraded",
    "IncidentLensLatencyBudgetSlowBurn": "degraded",
    "IncidentLensOOMKilled": "degraded",
    "IncidentLensContainerRestarting": "degraded",
    "IncidentLensImagePullFailure": "risk",
    "IncidentLensRolloutStuck": "risk",              # the old pod still serves (4.6 drill)
    "IncidentLensMemoryNearLimit": "risk",
    "IncidentLensCPUThrottling": "risk",
    "IncidentLensIncidentWebhookFailing": "risk",
    "IncidentLensPostgresConnectionsHigh": "risk",   # at 100% it becomes an outage
}

SEVERITY_MATRIX: dict[tuple[str, int], str] = {
    ("outage", 1): "sev1",
    ("outage", 2): "sev2",
    ("degraded", 1): "sev2",
    ("degraded", 2): "sev3",
    ("risk", 1): "sev4",
    ("risk", 2): "sev4",
}

DEFAULT_TIER = 2


@dataclass(frozen=True)
class Classification:
    category: str
    tier: int
    severity: str
    reason: str


def category_for(alertname: str, severity_label: str | None) -> str:
    """Known alerts use the table above; unknown ones fall back to their severity label."""
    if alertname in ALERT_CATEGORIES:
        return ALERT_CATEGORIES[alertname]
    return "degraded" if severity_label == "critical" else "risk"


def classify(alertname: str, severity_label: str | None, service: str,
             service_tiers: dict[str, int]) -> Classification:
    category = category_for(alertname, severity_label)
    tier = service_tiers.get(service, DEFAULT_TIER)
    severity = SEVERITY_MATRIX[(category, 1 if tier == 1 else 2)]
    article = "an" if category[0] in "aeiou" else "a"
    reason = f"{alertname} is {article} {category} alert on tier-{tier} service {service}"
    return Classification(category=category, tier=tier, severity=severity, reason=reason)


def worse(a: str, b: str) -> bool:
    """True if severity a is worse than b (sev1 is the worst)."""
    return a < b  # "sev1" < "sev2" < ... as text
