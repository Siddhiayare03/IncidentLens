"""Tests for GET /incidents/stats (MTTD, MTTA, MTTR) and correcting started_at."""

import textwrap
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.config import Settings, StatsExclusion, get_settings
from app.main import app
from tests.test_webhook import ago, alert, resolve, send


def test_stats_are_empty_at_first(client):
    body = client.get("/incidents/stats").json()

    assert body["days"] == 7
    assert body["total"] == 0
    assert body["mttr"] == {"count": 0, "mean_seconds": None, "median_seconds": None,
                            "p90_seconds": None, "max_seconds": None}
    assert body["excluded"] == [] and body["include_excluded"] is False


def test_mttd_mtta_mttr_from_one_incident(client):
    # The alert fired 30 min ago; the problem really began 40 min ago (found in the logs);
    # it cleared 10 min ago.
    a = alert(starts=ago(30))
    iid = send(client, a).json()["results"][0]["incident_id"]
    detected = datetime.fromisoformat(client.get(f"/incidents/{iid}").json()["detected_at"])
    began = detected - timedelta(minutes=10)
    assert client.patch(f"/incidents/{iid}", json={"started_at": began.isoformat()}).status_code == 200
    client.patch(f"/incidents/{iid}", json={"status": "acknowledged"})
    send(client, resolve(a, ends=(detected + timedelta(minutes=20)).isoformat()))

    body = client.get("/incidents/stats").json()

    assert body["total"] == 1
    assert body["by_source"] == {"alertmanager": 1}
    assert body["by_status"] == {"resolved": 1}
    assert body["mttd"] == {"count": 1, "mean_seconds": 600.0, "median_seconds": 600.0,
                            "p90_seconds": 600.0, "max_seconds": 600.0}
    assert body["mttr"] == {"count": 1, "mean_seconds": 1800.0, "median_seconds": 1800.0,
                            "p90_seconds": 1800.0, "max_seconds": 1800.0}
    assert body["mtta"]["count"] == 1
    assert 29 * 60 < body["mtta"]["mean_seconds"] < 31 * 60   # acknowledged ~30 min after detection


def test_mean_and_max_over_several_incidents(client):
    for service, minutes in (("orders", 10), ("payments", 30)):
        a = alert(service=service, starts=ago(minutes + 5))
        send(client, a)
        send(client, resolve(a, ends=ago(5)))

    mttr = client.get("/incidents/stats").json()["mttr"]

    assert mttr["count"] == 2
    assert mttr["mean_seconds"] == pytest.approx(1200, abs=2)
    assert mttr["max_seconds"] == pytest.approx(1800, abs=2)


def test_manual_incidents_have_no_mttd(client):
    client.post("/incidents", json={"title": "t", "service": "orders", "severity": "sev3"})

    body = client.get("/incidents/stats").json()

    assert body["by_source"] == {"manual": 1}
    assert body["mttd"]["count"] == 0


def resolved_incident(client, service: str, minutes: int) -> str:
    """An alert-opened incident that lasted `minutes`, resolved 1 minute ago. Returns its id."""
    a = alert(service=service, starts=ago(minutes + 1))
    iid = send(client, a).json()["results"][0]["incident_id"]
    send(client, resolve(a, ends=ago(1)))
    return iid


def test_median_and_p90_are_not_pulled_by_one_long_incident(client):
    for i, minutes in enumerate((5, 6, 7, 8, 1000)):
        resolved_incident(client, f"svc{i}", minutes)

    mttr = client.get("/incidents/stats").json()["mttr"]

    assert mttr["count"] == 5
    assert mttr["median_seconds"] == pytest.approx(7 * 60, abs=2)          # the middle one
    assert mttr["mean_seconds"] == pytest.approx(205.2 * 60, abs=2)        # pulled up by 1000
    # p90 interpolates between the 4th (8 min) and 5th (1000 min) value: 8 + 0.6 * 992
    assert mttr["p90_seconds"] == pytest.approx((8 + 0.6 * 992) * 60, abs=2)
    assert mttr["max_seconds"] == pytest.approx(1000 * 60, abs=2)


@pytest.fixture
def with_exclusions():
    """Run a test with STATS_EXCLUSIONS set; returns a function taking {id: (scope, reason)}."""
    def configure(rules: dict[str, tuple[str, str]]) -> None:
        settings = get_settings().model_copy(update={"stats_exclusions": {
            uuid.UUID(iid): StatsExclusion(scope=scope, reason=reason)
            for iid, (scope, reason) in rules.items()}})
        app.dependency_overrides[get_settings] = lambda: settings
    yield configure
    app.dependency_overrides.pop(get_settings, None)


def test_excluded_incidents_are_left_out_and_listed_with_their_reason(client, with_exclusions):
    normal = resolved_incident(client, "orders", 10)
    test_one = resolved_incident(client, "payments", 2)
    broken = resolved_incident(client, "inventory", 1300)
    with_exclusions({test_one: ("all", "Test alert sent by hand in 4.3"),
                     broken: ("timing", "Resolve message lost; closed by hand the next day")})

    body = client.get("/incidents/stats").json()

    assert body["total"] == 2                       # the test incident is not counted at all
    assert body["mttr"]["count"] == 1               # only the normal one has valid timing
    assert body["mttr"]["max_seconds"] == pytest.approx(600, abs=2)
    assert {(e["id"], e["scope"]) for e in body["excluded"]} == {(test_one, "all"), (broken, "timing")}
    assert next(e for e in body["excluded"] if e["id"] == broken)["reason"].startswith("Resolve message")
    assert normal not in {e["id"] for e in body["excluded"]}


def test_include_excluded_shows_the_raw_numbers(client, with_exclusions):
    resolved_incident(client, "orders", 10)
    test_one = resolved_incident(client, "payments", 2)
    with_exclusions({test_one: ("all", "Test alert sent by hand in 4.3")})

    body = client.get("/incidents/stats?include_excluded=true").json()

    assert body["include_excluded"] is True
    assert body["total"] == 2 and body["mttr"]["count"] == 2
    assert body["excluded"] == []


def test_excluding_changes_no_incident(client, with_exclusions):
    iid = resolved_incident(client, "orders", 10)
    before = client.get(f"/incidents/{iid}").json()
    with_exclusions({iid: ("all", "Test alert sent by hand in 4.3")})

    client.get("/incidents/stats")

    assert client.get(f"/incidents/{iid}").json() == before
    assert client.get("/incidents").json()["total"] == 1   # still listed everywhere else


def test_exclusions_outside_the_window_are_not_listed(client, with_exclusions):
    with_exclusions({"00000000-0000-0000-0000-000000000001": ("all", "An incident from long ago")})
    assert client.get("/incidents/stats").json()["excluded"] == []


def test_exclusions_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("STATS_EXCLUSIONS", '{"bd03bb0f-ab0f-43e6-9b1d-c1e36dae49e6": '
                                           '{"scope": "all", "reason": "Manual verification incident"}}')
    settings = Settings(_env_file=None)
    rule = next(iter(settings.stats_exclusions.values()))
    assert rule.scope == "all" and rule.reason == "Manual verification incident"


@pytest.mark.parametrize("value", [
    '{"bd03bb0f-ab0f-43e6-9b1d-c1e36dae49e6": {"scope": "some", "reason": "Manual verification"}}',
    '{"bd03bb0f-ab0f-43e6-9b1d-c1e36dae49e6": {"scope": "all", "reason": "short"}}',
    '{"not-a-uuid": {"scope": "all", "reason": "Manual verification incident"}}',
])
def test_a_bad_exclusion_stops_the_service_from_starting(monkeypatch, value):
    from pydantic import ValidationError
    monkeypatch.setenv("STATS_EXCLUSIONS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def deployed_exclusions() -> str:
    """The STATS_EXCLUSIONS block from the cluster's values file, as the pod will receive it.

    The value is a YAML block scalar (`KEY: |` followed by more-indented lines), so it is read
    by indentation; no YAML library is needed for this one key.
    """
    values = Path(__file__).resolve().parents[3] / "deploy/helm/values/incident-manager.yaml"
    lines = values.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "STATS_EXCLUSIONS: |")
    key_indent = len(lines[start]) - len(lines[start].lstrip())
    block = []
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= key_indent:
            break
        block.append(line)
    return textwrap.dedent("\n".join(block))


def test_the_deployed_exclusions_are_valid(monkeypatch):
    # A bad entry in deploy/helm/values/incident-manager.yaml would stop the pod from starting:
    # catch it here, in CI, before the merge.
    monkeypatch.setenv("STATS_EXCLUSIONS", deployed_exclusions())
    exclusions = Settings(_env_file=None).stats_exclusions
    assert exclusions, "expected at least one exclusion in the values file"
    assert {rule.scope for rule in exclusions.values()} <= {"all", "timing"}


@pytest.mark.parametrize("days", [0, 366])
def test_invalid_window_is_rejected(client, days):
    assert client.get(f"/incidents/stats?days={days}").status_code == 422


def test_list_filters_by_source(client):
    client.post("/incidents", json={"title": "t", "service": "orders", "severity": "sev3"})
    send(client, alert())

    items = client.get("/incidents?source=alertmanager").json()["items"]

    assert [i["source"] for i in items] == ["alertmanager"]


# ---------- Correcting started_at ----------

def test_started_at_cannot_be_after_detection(client):
    iid = send(client, alert(starts=ago(30))).json()["results"][0]["incident_id"]

    response = client.patch(f"/incidents/{iid}", json={"started_at": ago(20)})

    assert response.status_code == 422
    assert "cannot be later than when the incident was detected" in response.json()["detail"]


def test_started_at_cannot_be_in_the_future(client):
    iid = client.post("/incidents", json={"title": "t", "service": "orders", "severity": "sev3"}).json()["id"]
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    assert client.patch(f"/incidents/{iid}", json={"started_at": future}).status_code == 422


def test_started_at_correction_is_in_the_timeline(client):
    iid = client.post("/incidents", json={"title": "t", "service": "orders", "severity": "sev3"}).json()["id"]

    body = client.patch(f"/incidents/{iid}", json={"started_at": ago(60), "actor": "siddhi"}).json()

    event = body["events"][-1]
    assert event["kind"] == "start_time_changed"
    assert event["actor"] == "siddhi"
    assert event["message"].startswith("Start time corrected from ")
