"""Tests for automatic investigation (5.4, app/auto.py) and the Discord message (app/notify.py)."""

import asyncio
import logging
from datetime import timedelta
from uuid import UUID

import httpx2 as httpx
import pytest
from pydantic import SecretStr

from app.auto import AutoInvestigator, auto_llm
from app.config import Settings
from app.llm.client import FakeLlmClient
from app.main import start_auto_investigation
from app.notify import DISCORD_LIMIT, DiscordNotifier, build_message
from app.report import RcaReport
from app.routes import Clients
from tests.conftest import run
from tests.fakes import INCIDENT_ID, RCA_TOKEN, STARTED, llm_setup

WEBHOOK = "https://discord.com/api/webhooks/123456/very-secret-token-part"
IID = UUID(INCIDENT_ID)


def make_loop(world, *, minutes_after_start: float = 2, discord: str | None = WEBHOOK,
              llm=None, **settings_overrides) -> AutoInvestigator:
    """A loop wired to the fake world, with its clock `minutes_after_start` after the incident opened."""
    settings = Settings(_env_file=None, rca_token=RCA_TOKEN, auto_investigation_enabled=True,
                        discord_webhook_url=discord, **settings_overrides)
    http, kube = world.clients()
    clients = Clients(http=http, kube=kube)
    notifier = DiscordNotifier(settings.discord_webhook_url, http)
    now = STARTED + timedelta(minutes=minutes_after_start)
    return AutoInvestigator(settings, clients, llm or llm_setup(FakeLlmClient("auto")), notifier,
                            clock=lambda: now)


# ------------------------------------------------------------------ the happy path
def test_a_new_incident_is_investigated_stored_and_posted(world):
    result = run(make_loop(world).run_once())

    assert result.investigated == [IID]
    [stored] = world.stored_reports
    assert stored["report"]["trigger"] == "auto"
    assert stored["method"] == "rules-v1+llm-fake"          # the free fake, as configured
    [message] = world.discord_messages
    assert "Automatic RCA" in message["content"] and "payments" in message["content"]
    assert message["allowed_mentions"] == {"parse": []}     # can never ping anyone


def test_each_incident_is_investigated_and_posted_only_once(world):
    loop = make_loop(world)
    run(loop.run_once())
    second = run(loop.run_once())

    assert second.investigated == []
    assert len(world.stored_reports) == 1 and len(world.discord_messages) == 1


def test_after_a_restart_nothing_is_repeated(world):
    run(make_loop(world).run_once())
    restarted = make_loop(world)            # new process: empty memory
    result = run(restarted.run_once())

    assert result.already_done == [IID]     # the stored report says it is done
    assert len(world.stored_reports) == 1 and len(world.discord_messages) == 1


def test_an_incident_investigated_by_hand_is_left_alone(world):
    world.has_manual_rca = True
    result = run(make_loop(world).run_once())

    assert result.already_done == [IID]
    assert world.stored_reports == [] and world.discord_messages == []


# ------------------------------------------------------------------ which incidents
def test_a_brand_new_incident_waits_for_related_alerts(world):
    result = run(make_loop(world, minutes_after_start=0.2).run_once())   # 12 s < 30 s

    assert result.waiting == [IID] and world.stored_reports == []


def test_an_old_incident_is_left_alone(world):
    result = run(make_loop(world, minutes_after_start=121).run_once())   # > 2 h

    assert result.investigated == [] and world.stored_reports == []


def test_acknowledged_incidents_are_investigated_too(world):
    world.incident_list[0]["status"] = "acknowledged"
    assert run(make_loop(world).run_once()).investigated == [IID]


def test_manual_and_resolved_incidents_are_not_investigated(world):
    world.incident_list = [
        {**world.incident_list[0], "source": "manual"},
        {**world.incident_list[0], "id": "22222222-2222-3333-4444-555555555555", "status": "resolved"},
    ]
    result = run(make_loop(world).run_once())

    assert result.investigated == [] and world.stored_reports == []
    asked = [r for r in world.requests if r.url.path == "/incidents"]
    assert {r.url.params["source"] for r in asked} == {"alertmanager"}
    assert {r.url.params["status"] for r in asked} == {"open", "acknowledged"}


def test_if_it_cannot_tell_whether_a_report_exists_it_waits(world):
    world.rca_lookup_status = 500
    result = run(make_loop(world).run_once())

    assert result.unknown == [IID]
    assert result.investigated == [] and world.stored_reports == []   # better late than twice


# ------------------------------------------------------------------ failures and retries
def test_a_failed_store_is_retried_then_given_up_after_three_tries(world, caplog):
    world.rca_store_status = 503
    loop = make_loop(world)
    rounds = [run(loop.run_once()) for _ in range(4)]

    assert [r.failed for r in rounds[:2]] == [[IID], [IID]]
    assert rounds[2].gave_up == [IID]
    assert rounds[3].failed == [] and rounds[3].gave_up == []   # not tried a fourth time
    assert world.discord_messages == []                       # nothing stored: nothing posted
    assert "gave up after 3 tries" in caplog.text


def test_it_recovers_when_storing_works_again(world):
    world.rca_store_status = 503
    loop = make_loop(world)
    run(loop.run_once())
    world.rca_store_status = 201
    assert run(loop.run_once()).investigated == [IID]
    assert len(world.discord_messages) == 1


def test_incident_manager_down_fails_the_round_not_the_loop(world):
    world.list_status = 503
    loop = make_loop(world)
    with pytest.raises(httpx.HTTPStatusError):
        run(loop.run_once())

    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError
    loop.sleep = sleep
    with pytest.raises(asyncio.CancelledError):
        run(loop.run_forever())
    assert sleeps == [30, 30, 30]                              # it kept going after each error


# ------------------------------------------------------------------ Discord can't break anything
@pytest.mark.parametrize("problem", ["status", "unreachable"])
def test_a_discord_failure_does_not_break_the_investigation(world, caplog, problem):
    if problem == "status":
        world.discord_status = 500
    else:
        world.discord_error = httpx.ConnectError("connection refused")
    loop = make_loop(world)
    result = run(loop.run_once())

    assert result.investigated == [IID] and len(world.stored_reports) == 1
    assert "not sent" in caplog.text
    assert "very-secret-token-part" not in caplog.text        # the URL is never logged
    run(loop.run_once())
    assert len(world.discord_messages) == 1                   # not retried: no duplicate later


def test_without_a_webhook_url_there_is_no_message(world):
    result = run(make_loop(world, discord=None).run_once())

    assert result.investigated == [IID] and world.discord_messages == []


def test_the_webhook_url_never_appears_in_any_log(world, caplog):
    caplog.set_level(logging.DEBUG)
    run(make_loop(world).run_once())
    assert "very-secret-token-part" not in caplog.text


# ------------------------------------------------------------------ no paid AI automatically
def test_automatic_runs_never_use_the_paid_ai_by_default():
    paid = llm_setup(object(), provider="anthropic")
    off = auto_llm(Settings(_env_file=None), paid)

    assert off.client is None and "AUTO_INVESTIGATION_ALLOW_PAID_AI" in off.unavailable
    assert auto_llm(Settings(_env_file=None, auto_investigation_allow_paid_ai=True), paid) is paid


def test_the_free_fake_is_kept_for_automatic_runs():
    fake = llm_setup(FakeLlmClient("auto"))
    assert auto_llm(Settings(_env_file=None), fake) is fake


def test_paid_ai_off_still_gives_a_rules_report(world):
    loop = make_loop(world, llm=llm_setup(object(), provider="anthropic"))
    run(loop.run_once())

    [stored] = world.stored_reports
    assert stored["method"] == "rules-v1"
    assert stored["report"]["llm"]["status"] == "skipped"


# ------------------------------------------------------------------ the message
def report(**overrides) -> RcaReport:
    base = {
        "incident_id": INCIDENT_ID, "service": "orders", "method": "rules-v1+llm-fake",
        "conclusion": "root_cause", "summary": "Probable root cause: bad_image.",
        "root_cause": {"cause": "bad_image", "title": "The new image can't be pulled", "tier": "mechanism",
                       "explanation": "x", "confidence": 0.8, "triggered_by": ["E1"],
                       "supporting": [], "contradicting": []},
        "contributing": [], "alternatives": [], "ruled_out": [], "missing_sources": [],
        "window": {"start": STARTED.isoformat(), "end": STARTED.isoformat(), "incident_start": STARTED.isoformat()},
        "generated_at": STARTED.isoformat(), "duration_seconds": 0.5, "evidence": [], "errors": [],
        "agreement": "agree", "trigger": "auto",
    }
    return RcaReport.model_validate({**base, **overrides})


def test_the_message_says_cause_confidence_and_that_it_is_advice():
    content = build_message(report(), "orders: image pull failing")["content"]

    assert "**bad_image** (80 % confidence)" in content
    assert "AI second opinion agrees" in content
    assert "advice only" in content and "11111111" in content


def test_an_inconclusive_report_says_so():
    content = build_message(report(conclusion="inconclusive", root_cause=None, agreement=None), "t")["content"]
    assert "Inconclusive" in content and "no AI second opinion" in content


def test_a_huge_summary_is_cut_to_fit_discord():
    message = build_message(report(summary="x " * 5000), "t" * 500)
    assert len(message["content"]) <= DISCORD_LIMIT


def test_everyone_mentions_are_text_only():
    message = build_message(report(summary="log line: @everyone panic"), "t")
    assert "@everyone" in message["content"] and message["allowed_mentions"] == {"parse": []}


# ------------------------------------------------------------------ settings and start-up
def test_only_discord_webhook_urls_are_used(world, caplog):
    # Not an error (pydantic would print the value): Discord is switched off, with a warning.
    settings = Settings(_env_file=None, rca_token=RCA_TOKEN, auto_investigation_enabled=True,
                        discord_webhook_url="https://evil.example.com/hook-secret-xyz")
    assert settings.discord_webhook_url is None
    http, kube = world.clients()

    async def start_and_stop():
        task = start_auto_investigation(settings, Clients(http, kube), llm_setup())
        task.cancel()
    run(start_and_stop())
    assert "not a Discord webhook URL" in caplog.text
    assert "hook-secret-xyz" not in caplog.text                 # the value is never echoed


def test_an_empty_webhook_url_means_no_discord():
    assert Settings(_env_file=None, discord_webhook_url="").discord_webhook_url is None


def test_the_webhook_url_is_hidden_when_printed():
    settings = Settings(_env_file=None, discord_webhook_url=WEBHOOK)
    assert isinstance(settings.discord_webhook_url, SecretStr)
    assert "very-secret" not in repr(settings) and "very-secret" not in str(settings.discord_webhook_url)


def test_the_loop_is_off_unless_switched_on(world):
    http, kube = world.clients()
    assert start_auto_investigation(Settings(_env_file=None, rca_token=RCA_TOKEN),
                                    Clients(http, kube), llm_setup()) is None


def test_the_loop_does_not_start_without_the_rca_token(world, caplog):
    http, kube = world.clients()
    settings = Settings(_env_file=None, auto_investigation_enabled=True)
    assert start_auto_investigation(settings, Clients(http, kube), llm_setup()) is None
    assert "RCA_TOKEN is not set" in caplog.text


# ------------------------------------------------------------------ unchanged guarantees
def test_manual_investigation_still_works_and_says_manual(client, world):
    from app.config import get_settings
    from app.main import app
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, rca_token=RCA_TOKEN)
    body = client.post("/investigations", json={"incident_id": INCIDENT_ID}).json()

    assert body["stored"] is True and body["trigger"] == "manual"
    assert world.stored_reports[0]["report"]["trigger"] == "manual"
    assert world.discord_messages == []                 # only automatic runs post to Discord


def test_the_loop_writes_only_the_report_and_the_discord_message(world):
    run(make_loop(world).run_once())

    writes = {(r.method, r.url.host, r.url.path.rsplit("/", 1)[-1])
              for r in world.requests if r.method != "GET"}
    assert writes == {("POST", "incident-manager", "rca"), ("POST", "discord.com", "very-secret-token-part")}
    assert all(r.method == "GET" for r in world.requests if r.url.host == "kube")
