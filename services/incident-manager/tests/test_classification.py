"""Tests for severity classification (app/classification.py)."""

import pytest

from app.classification import ALERT_CATEGORIES, classify, worse

TIERS = {"orders": 1, "payments": 1, "inventory": 2}


@pytest.mark.parametrize("alertname, service, expected", [
    ("IncidentLensServiceDown", "payments", "sev1"),          # outage, tier 1
    ("IncidentLensServiceDown", "inventory", "sev2"),         # outage, tier 2
    ("IncidentLensAvailabilityBudgetFastBurn", "orders", "sev1"),
    ("IncidentLensHighLatency", "orders", "sev2"),            # degraded, tier 1
    ("IncidentLensHighLatency", "inventory", "sev3"),         # degraded, tier 2
    ("IncidentLensOOMKilled", "payments", "sev2"),
    ("IncidentLensImagePullFailure", "payments", "sev4"),     # risk: never above sev4
    ("IncidentLensCPUThrottling", "inventory", "sev4"),
    ("IncidentLensServiceDown", "brand-new-service", "sev2"), # unknown service = tier 2
])
def test_severity_matrix(alertname, service, expected):
    assert classify(alertname, None, service, TIERS).severity == expected


@pytest.mark.parametrize("severity_label, category", [("critical", "degraded"), ("warning", "risk"), (None, "risk")])
def test_unknown_alerts_fall_back_to_their_severity_label(severity_label, category):
    result = classify("SomeoneElsesAlert", severity_label, "orders", TIERS)

    assert result.category == category


def test_reason_explains_the_decision():
    result = classify("IncidentLensServiceDown", "critical", "payments", TIERS)

    assert result.reason == "IncidentLensServiceDown is an outage alert on tier-1 service payments"


def test_every_alert_rule_in_the_repo_is_classified():
    # A new alert rule must be added to ALERT_CATEGORIES on purpose, not by accident of fallback.
    import pathlib
    import re

    rules_dir = pathlib.Path(__file__).resolve().parents[3] / "deploy/helm/incidentlens-monitoring/rules"
    if not rules_dir.exists():
        pytest.skip("rules folder not available (e.g. inside the Docker image)")
    names = set(re.findall(r"- alert: (\S+)", "".join(p.read_text() for p in rules_dir.glob("*.yaml"))))

    assert names, "no alert rules found"
    assert names - set(ALERT_CATEGORIES) == set()


def test_worse():
    assert worse("sev1", "sev2")
    assert not worse("sev3", "sev3")
    assert not worse("sev4", "sev1")
