"""The remediator: catalogue, pre-checks, dry run, execution, recovery check, proposals, safety."""

import asyncio
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import actions
from app.actions import ALLOWLIST, build_request, suggest
from app.checks import common_checks, restart_checks, sync_checks, verify_recovery
from app.argocd import ArgoCD
from app.clients import IncidentManager, Kube
from app.executor import Executor
from app.loop import Remediator
from app.notify import DiscordNotifier
from tests.fakes import (ARGO_TOKEN, DISCORD, INCIDENT_ID, NOW, TOKEN, World, application, deployment,
                         iso, pod, settings)


def run(coro):
    return asyncio.run(coro)


async def no_sleep(_seconds: float) -> None:
    return None


def build(world: World, **overrides):
    s = settings(**overrides)
    http = world.client()
    im = IncidentManager(http, s)
    notifier = DiscordNotifier(s.discord_webhook_url, http)
    clock = iter(range(0, 100_000, 5))   # each recovery poll "takes" 5 s: no real waiting
    executor = Executor(s, im, Kube(world.kube_client(), s), notifier,
                        ArgoCD(world.argocd_client(), s), sleep=no_sleep, clock=lambda: next(clock))
    return Remediator(s, im, executor, notifier), executor


# ------------------------------------------------------------------ the catalogue
def test_the_allowlist_is_exactly_the_approved_one():
    assert ALLOWLIST == {"sync_app": {"orders", "payments", "inventory"},
                         "restart_deployment": {"orders", "payments", "inventory"}}


@pytest.mark.parametrize("cause, service, expected", [
    ("bad_image", "orders", "sync_app"),
    ("bad_config", "payments", "sync_app"),
    ("dependency_unreachable", "inventory", "restart_deployment"),
    ("oom", "payments", None), ("cpu_saturation", "payments", None), ("traffic_spike", "orders", None),
    ("chaos_experiment", "payments", None), ("recent_change", "orders", None),
    ("db_down", "orders", None), ("db_connections_exhausted", "postgres", None),
    ("bad_image", "postgres", None), ("bad_image", "incident-manager", None),
])
def test_suggestions(cause, service, expected):
    rca = {"id": 1, "conclusion": "root_cause", "root_cause": cause, "confidence": 0.9}
    s = suggest(rca, service)
    assert (s.action if s else None) == expected
    if s:
        assert s.target == service and "RCA #1" in s.reason and "90 %" in s.reason


def test_an_inconclusive_rca_suggests_nothing():
    assert suggest({"id": 1, "conclusion": "inconclusive", "root_cause": None}, "orders") is None


def test_requests_are_built_only_for_the_allowlist():
    with pytest.raises(ValueError):
        build_request("sync_app", "postgres", namespace="incidentlens", argocd_namespace="argocd",
                      revision="main", now_iso="t", remediation_id=1)
    with pytest.raises(ValueError):
        build_request("delete_pod", "orders", namespace="incidentlens", argocd_namespace="argocd",
                      revision="main", now_iso="t", remediation_id=1)


def test_the_two_requests():
    sync = build_request("sync_app", "orders", namespace="incidentlens", argocd_namespace="argocd",
                         revision="main", now_iso="t", remediation_id=7)
    assert (sync.api, sync.method, sync.path) == ("argocd", "POST", "/api/v1/applications/orders/sync")
    assert sync.body == {"appNamespace": "argocd", "revision": "main", "prune": False, "dryRun": False}
    restart = build_request("restart_deployment", "inventory", namespace="incidentlens",
                            argocd_namespace="argocd", revision=None, now_iso="2026-12-10T10:00:00+00:00",
                            remediation_id=8)
    assert restart.path == "/apis/apps/v1/namespaces/incidentlens/deployments/inventory"
    assert restart.body == {"spec": {"template": {"metadata": {"annotations": {
        "kubectl.kubernetes.io/restartedAt": "2026-12-10T10:00:00+00:00"}}}}}
    assert (restart.api, restart.method) == ("kubernetes", "PATCH")


# ------------------------------------------------------------------ pre-checks
def _remediation(rid=1, target="orders", status="running", claimed_minutes_ago=None):
    claimed = iso(NOW - timedelta(minutes=claimed_minutes_ago)) if claimed_minutes_ago is not None else None
    return {"id": rid, "action": "sync_app", "target": target, "status": status, "claimed_at": claimed}


def _common(history, incident_status="open"):
    checks = common_checks(_remediation(), {"status": incident_status}, history, now=NOW,
                           cooldown_minutes=10, max_per_hour=5)
    return {c.name: c for c in checks}


def test_common_checks_pass_on_a_quiet_system():
    assert all(c.ok for c in _common([]).values())


def test_an_ended_incident_is_refused():
    assert not _common([], incident_status="resolved")["incident_active"].ok


def test_cooldown_per_target():
    checks = _common([_remediation(2, status="succeeded", claimed_minutes_ago=4)])
    assert not checks["target_cooldown"].ok and "#2" in checks["target_cooldown"].detail
    assert _common([_remediation(2, status="succeeded", claimed_minutes_ago=11)])["target_cooldown"].ok
    assert _common([_remediation(2, target="payments", status="succeeded", claimed_minutes_ago=1)])["target_cooldown"].ok


def test_dry_runs_and_refusals_do_not_count_for_the_limits():
    history = [_remediation(i, status=s, claimed_minutes_ago=1) for i, s in
               enumerate(["dry_run", "refused"] * 4, start=2)]
    checks = _common(history)
    assert checks["target_cooldown"].ok and checks["hourly_limit"].ok


def test_hourly_limit():
    history = [_remediation(i, target=t, status="succeeded", claimed_minutes_ago=20 + i)
               for i, t in enumerate(["payments", "inventory"] * 3, start=2)][:5]
    assert not _common(history)["hourly_limit"].ok


def test_sync_needs_an_out_of_sync_app():
    in_sync = {c.name: c for c in sync_checks(application(sync="Synced", health="Healthy"), "orders")}
    assert not in_sync["app_out_of_sync"].ok
    assert "revert that commit" in in_sync["app_out_of_sync"].detail
    assert all(c.ok for c in sync_checks(application(), "orders"))
    assert not {c.name: c for c in sync_checks(application(phase="Running"), "orders")}["no_operation_running"].ok
    assert not sync_checks(None, "orders")[0].ok


def test_a_restart_cannot_fix_a_bad_image():
    checks = {c.name: c for c in restart_checks(deployment(), [pod(waiting="ImagePullBackOff")], "orders")}
    assert not checks["not_an_image_problem"].ok and "sync_app" in checks["not_an_image_problem"].detail


def test_no_restart_during_a_rollout():
    checks = {c.name: c for c in restart_checks(deployment(generation=6, observed=5), [pod()], "orders")}
    assert not checks["no_rollout_in_progress"].ok
    assert all(c.ok for c in restart_checks(deployment(), [pod()], "orders"))


# ------------------------------------------------------------------ the recovery check
def test_recovery_is_waited_for():
    world = World()
    world._polls_since_patch = 0          # as if the action had just been sent
    world.heal_after_polls = 3
    kube = Kube(world.kube_client(), settings())
    ticks = iter(range(0, 1000, 5))
    v = run(verify_recovery(kube, "sync_app", "orders", before_generation=5, timeout=60, poll=5,
                            sleep=no_sleep, clock=lambda: next(ticks)))
    assert v.ok and "Synced/Healthy" in v.detail and v.observations


def test_no_recovery_is_reported_not_hidden():
    world = World()
    world.heal_after_polls = None
    kube = Kube(world.kube_client(), settings())
    ticks = iter(range(0, 1000, 10))
    v = run(verify_recovery(kube, "sync_app", "orders", before_generation=5, timeout=30, poll=10,
                            sleep=no_sleep, clock=lambda: next(ticks)))
    assert not v.ok and "not recovered after 30 s" in v.detail and "ImagePullBackOff" in v.detail


# ------------------------------------------------------------------ dry run (the C4a mode)
def test_dry_run_checks_and_reports_but_changes_nothing():
    world = World()
    world.add_remediation()
    remediator, _ = build(world)

    result = run(remediator.run_once())

    assert result.outcomes == {1: "dry_run"}
    r = world.remediations[0]
    assert r["status"] == "dry_run" and "Nothing was changed" in r["outcome_summary"]
    assert r["outcome"]["mode"] == "dry-run"
    assert r["outcome"]["request"]["path"] == "/api/v1/applications/orders/sync"
    assert all(c["ok"] for c in r["outcome"]["prechecks"])
    assert world.sent("PATCH") == [] and world.sent("POST", "kube") == [] and world.sent("DELETE", "kube") == []
    assert [q for q in world.requests if q.url.host == "argocd"] == []
    assert "dry run" in world.discord[-1]["content"]


def test_dry_run_is_the_default():
    assert settings().remediation_mode == "dry-run"


def test_a_failed_precheck_refuses_even_in_dry_run():
    world = World()
    world.apps["orders"] = application(sync="Synced", health="Healthy")
    world.add_remediation()
    remediator, _ = build(world)

    run(remediator.run_once())

    r = world.remediations[0]
    assert r["status"] == "refused" and "app_out_of_sync" in r["outcome_summary"]
    assert "request" not in r["outcome"]


# ------------------------------------------------------------------ execute (switched on in C4b)
def test_execute_sync_asks_argocd_once_and_verifies_recovery():
    world = World()
    world.add_remediation()
    remediator, _ = build(world, remediation_mode="execute")

    run(remediator.run_once())

    r = world.remediations[0]
    assert r["status"] == "succeeded", r["outcome_summary"]
    assert r["outcome"]["verification"]["ok"]
    [sync] = world.sent("POST", "argocd")
    assert sync.url.path == "/api/v1/applications/orders/sync"
    assert json.loads(sync.content) == {"appNamespace": "argocd", "revision": "main",
                                        "prune": False, "dryRun": False}
    assert world.sent("PATCH") == []           # never a write to the Application through Kubernetes
    assert world.discord[-1]["content"].startswith("✅")


def test_a_restart_patches_only_the_deployment():
    world = World()
    world.pods = {}
    world.add_remediation(action="restart_deployment", target="inventory")
    remediator, _ = build(world, remediation_mode="execute")

    run(remediator.run_once())

    assert world.remediations[0]["status"] == "succeeded"
    [patch] = world.sent("PATCH")
    assert patch.url.path == "/apis/apps/v1/namespaces/incidentlens/deployments/inventory"
    # The remediator names itself in managedFields (not "python-httpx2").
    assert patch.url.params.get("fieldManager") == "incidentlens-remediator"


def test_forbidden_by_the_role_or_policy_is_a_clear_failure():
    world = World()
    world.patch_status = 403
    world.pods = {}
    world.add_remediation(action="restart_deployment", target="inventory")
    remediator, _ = build(world, remediation_mode="execute")

    run(remediator.run_once())

    r = world.remediations[0]
    assert r["status"] == "failed" and "HTTP 403" in r["outcome_summary"]
    assert "Role or the admission policy" in r["outcome_summary"]


def test_forbidden_by_the_argocd_account_is_a_clear_failure():
    world = World()
    world.argocd_status = 403
    world.add_remediation()
    remediator, _ = build(world, remediation_mode="execute")

    run(remediator.run_once())

    r = world.remediations[0]
    assert r["status"] == "failed" and "Argo CD account does not allow it" in r["outcome_summary"]


def test_an_invalid_argocd_token_is_a_clear_failure():
    world = World()
    world.add_remediation()
    remediator, _ = build(world, remediation_mode="execute", argocd_token="eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.wrong-signature")

    run(remediator.run_once())

    r = world.remediations[0]
    assert r["status"] == "failed" and "invalid or expired" in r["outcome_summary"]


def test_without_an_argocd_token_a_sync_is_refused_before_anything_is_sent():
    world = World()
    world.add_remediation()
    remediator, _ = build(world, remediation_mode="execute", argocd_token=None)

    run(remediator.run_once())

    r = world.remediations[0]
    assert r["status"] == "refused" and "argocd_account" in r["outcome_summary"]
    assert world.sent("POST", "argocd") == [] and world.sent("PATCH") == []


def test_a_dry_run_does_not_need_the_argocd_token():
    world = World()
    world.add_remediation()
    remediator, _ = build(world, argocd_token=None)

    run(remediator.run_once())

    r = world.remediations[0]
    assert r["status"] == "dry_run"
    assert r["outcome"]["request"]["api"] == "argocd"
    assert world.sent("POST", "argocd") == []


def test_no_recovery_means_failed_and_no_second_attempt():
    world = World()
    world.heal_after_polls = None
    world.add_remediation()
    remediator, _ = build(world, remediation_mode="execute", verify_timeout_seconds=30)

    run(remediator.run_once())

    r = world.remediations[0]
    assert r["status"] == "failed" and "A person should look now" in r["outcome_summary"]
    assert len(world.sent("POST", "argocd")) == 1     # no retry, no rollback
    assert world.sent("PATCH") == []


# ------------------------------------------------------------------ claims and errors
def test_a_lost_claim_does_nothing():
    world = World()
    world.claim_conflict = True
    world.add_remediation()
    remediator, _ = build(world, remediation_mode="execute")

    assert run(remediator.run_once()).outcomes == {1: "lost"}
    assert world.sent("PATCH") == [] and world.discord == []


def test_an_unexpected_error_is_reported_as_failed(monkeypatch):
    world = World()
    world.add_remediation()
    remediator, executor = build(world)

    async def broken(*_args, **_kwargs):
        raise RuntimeError("bug")
    monkeypatch.setattr(executor.kube, "application", broken)

    run(remediator.run_once())
    r = world.remediations[0]
    assert r["status"] == "failed" and "RuntimeError" in r["outcome_summary"]


def test_discord_down_does_not_break_a_remediation():
    world = World()
    world.discord_status = 500
    world.add_remediation()
    remediator, _ = build(world)

    run(remediator.run_once())
    assert world.remediations[0]["status"] == "dry_run"


# ------------------------------------------------------------------ proposals
def test_a_bad_image_rca_gets_one_proposal():
    world = World()
    remediator, _ = build(world)

    first = run(remediator.run_once())
    second = run(remediator.run_once())

    assert first.proposed == [1] and second.proposed == []
    r = world.remediations[0]
    assert (r["action"], r["target"], r["status"], r["rca_id"]) == ("sync_app", "orders", "proposed", 41)
    message = world.discord[0]["content"]
    assert "Suggested fix" in message and "-Approve 1" in message and "dry run" in message
    assert TOKEN not in message and DISCORD not in json.dumps(world.discord)
    assert world.discord[0]["allowed_mentions"] == {"parse": []}


def test_a_proposal_is_never_approved_by_the_remediator():
    world = World()
    remediator, _ = build(world)
    run(remediator.run_once())
    run(remediator.run_once())
    assert world.remediations[0]["status"] == "proposed"
    assert not any(r.url.path.endswith(("/approve", "/reject")) for r in world.requests)


def test_no_new_proposal_after_a_rejection():
    world = World()
    world.add_remediation(status="rejected", source="auto")
    remediator, _ = build(world)
    assert run(remediator.run_once()).proposed == []


@pytest.mark.parametrize("change", [
    lambda w: w.rcas.update({INCIDENT_ID: {"id": 41, "conclusion": "root_cause", "root_cause": "oom"}}),
    lambda w: w.rcas.update({INCIDENT_ID: {"id": 41, "conclusion": "inconclusive", "root_cause": None}}),
    lambda w: w.rcas.clear(),
    lambda w: w.incidents[INCIDENT_ID].update(created_at=iso(NOW - timedelta(hours=3))),
    lambda w: w.incidents[INCIDENT_ID].update(service="postgres"),
])
def test_no_proposal_without_a_matching_fix(change):
    world = World()
    change(world)
    remediator, _ = build(world)
    assert run(remediator.run_once()).proposed == []


def test_automatic_proposals_can_be_switched_off():
    world = World()
    remediator, _ = build(world, auto_propose=False)
    assert run(remediator.run_once()).proposed == []


def test_one_bad_incident_does_not_stop_the_round():
    world = World()
    world.incidents["bad"] = {"id": "bad", "service": "orders", "status": "open", "title": "t",
                              "created_at": "not a date"}
    remediator, _ = build(world)
    result = run(remediator.run_once())
    assert result.proposed == [1] and result.errors == ["bad: ValueError"]


# ------------------------------------------------------------------ the safety net
@pytest.mark.parametrize("action,target", [("sync_app", "orders"), ("restart_deployment", "payments")])
def test_only_reads_and_the_one_allowlisted_request_are_sent(action, target):
    world = World()
    world.pods = {}
    world.add_remediation(action=action, target=target)
    remediator, _ = build(world, remediation_mode="execute")
    run(remediator.run_once())
    assert world.remediations[0]["status"] == "succeeded", world.remediations[0]["outcome_summary"]

    writes = []
    for request in world.requests:
        if request.url.host == "kube":
            assert request.method in ("GET", "PATCH")
            if request.method == "PATCH":
                writes.append(request)
                assert request.url.path == actions.deployment_path("incidentlens", target)
                body = json.loads(request.content)
                annotations = body["spec"]["template"]["metadata"]["annotations"]
                assert list(annotations) == [actions.RESTART_ANNOTATION]     # nothing else
                assert body == {"spec": {"template": {"metadata": {"annotations": annotations}}}}
        if request.url.host == "argocd":
            writes.append(request)
            assert request.method == "POST" and request.url.path == actions.sync_path(target)
    assert len(writes) == 1                  # exactly one write, to the right API


def test_clients_refuse_requests_meant_for_the_other_api():
    s = settings()
    world = World()
    sync = build_request("sync_app", "orders", namespace="incidentlens", argocd_namespace="argocd",
                         revision="main", now_iso="t", remediation_id=1)
    restart = build_request("restart_deployment", "orders", namespace="incidentlens",
                            argocd_namespace="argocd", revision=None, now_iso="t", remediation_id=1)
    with pytest.raises(ValueError):
        run(Kube(world.kube_client(), s).send(sync))
    with pytest.raises(ValueError):
        run(ArgoCD(world.argocd_client(), s).send(restart))
    assert world.requests == []


def test_the_http_client_does_not_log_request_urls():
    """httpx2 logs each request URL at INFO, and the Discord webhook URL IS a secret."""
    import logging
    from app.logging_config import setup_logging
    setup_logging("DEBUG", "json", "remediator")
    assert logging.getLogger("httpx2").getEffectiveLevel() >= logging.WARNING


def test_tokens_never_appear_in_reports_logs_or_discord(caplog):
    from app.logging_config import setup_logging
    setup_logging("DEBUG", "json", "remediator")                  # the production logging configuration
    caplog.set_level("DEBUG", logger="app")
    world = World()
    world.add_remediation(rid=1)
    world.add_remediation(rid=2, action="restart_deployment", target="payments")
    world.pods = {}
    remediator, _ = build(world, remediation_mode="execute", target_cooldown_minutes=0)
    run(remediator.run_once())

    stored = json.dumps([r.get("outcome") for r in world.remediations]) + \
        json.dumps([r.get("outcome_summary") for r in world.remediations])
    for secret in (ARGO_TOKEN, TOKEN, DISCORD):
        assert secret not in stored
        assert secret not in caplog.text
        assert secret not in json.dumps(world.discord)


def test_no_ai_in_the_execution_path():
    """The remediator acts only on fixed rules: no LLM client, no investigator code."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    requirements = (root / "requirements.txt").read_text().lower()
    for package in ("anthropic", "openai", "langgraph", "langchain"):
        assert package not in requirements
    for source in (root / "app").glob("*.py"):
        text = source.read_text(encoding="utf-8").lower()
        assert "import anthropic" not in text and "app.llm" not in text and "langgraph" not in text


def test_the_http_api_cannot_trigger_an_action():
    from app.main import app
    methods = {m for route in app.routes for m in getattr(route, "methods", set())}
    assert methods <= {"GET", "HEAD"}
    with TestClient(app) as client:
        catalogue = client.get("/actions").json()
    assert catalogue["mode"] in ("dry-run", "execute")
    assert set(catalogue) == {"mode", "argocd_account_configured", "argocd_token_rejected",
                              "allowlist", "suggestions"}
    assert catalogue["allowlist"]["sync_app"] == ["inventory", "orders", "payments"]


def test_without_a_token_the_loop_does_not_start(caplog):
    from app.main import start_loop
    world = World()
    assert start_loop(settings(remediator_token=None), world.client(), world.client()) is None
    assert "REMEDIATOR_TOKEN is not set" in caplog.text


def test_a_non_discord_url_is_dropped_without_logging_it():
    s = settings(discord_webhook_url="https://evil.example/hook-secret")
    assert s.discord_webhook_url is None and s._discord_url_rejected


@pytest.mark.parametrize("bad", [
    "function New-ArgoCdTokenSecret {\r\n    $token = (Get-Clipboard -Raw).Trim()\r\n}",   # what really happened
    "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig",      # pasted with the scheme
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig\n",           # trailing newline: an illegal header
    "not-a-jwt-but-long-enough-0123456789",
])
def test_a_value_that_is_not_an_argocd_token_is_dropped_and_never_logged(bad, caplog):
    from app.main import start_loop
    s = settings(argocd_token=bad, remediation_mode="execute")
    assert s.argocd_token is None and s._argocd_token_rejected
    world = World()

    async def start_and_stop():
        start_loop(s, world.client(), world.client(), world.argocd_client()).cancel()
    run(start_and_stop())
    assert "ARGOCD_TOKEN is not an Argo CD token" in caplog.text
    assert bad.strip() not in caplog.text and "Get-Clipboard" not in caplog.text


def test_a_jwt_shaped_token_is_kept():
    s = settings()
    assert s.argocd_token is not None and not s._argocd_token_rejected


def test_actions_shows_a_rejected_argocd_token(monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "settings", settings(argocd_token="clipboard text, not a token"))
    catalogue = main.actions()
    assert catalogue["argocd_account_configured"] is False and catalogue["argocd_token_rejected"] is True
