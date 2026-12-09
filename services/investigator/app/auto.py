"""Automatic investigation (Milestone 5.4): every new incident is investigated once, by itself.

A reconcile loop, the pattern Kubernetes controllers use: compare what should be ("every new
incident has an RCA report") with what is, and fix the difference. Every AUTO_POLL_SECONDS:

    1. ask incident-manager for open and acknowledged incidents opened by Alertmanager
    2. leave out the ones that are too young (AUTO_SETTLE_SECONDS: related alerts still attaching),
       too old (AUTO_MAX_AGE_MINUTES), or already given up on
    3. for each one left: does it already have an RCA report?  (GET /incidents/{id}/rca;
       if incident-manager can't say, that incident waits for the next round)
         yes -> nothing to do (investigated by hand, or by this loop before a restart)
         no  -> investigate and store the report, exactly like POST /investigations;
                then post the summary to Discord
    4. a failed investigation is retried on the next rounds, AUTO_MAX_ATTEMPTS tries in all

Why no duplicates:
- "Has a stored report" is the record of what is done. It lives in incident-manager's database,
  so it survives a restart of this pod. Alertmanager re-sending an alert changes nothing: the
  incident already has its report.
- If incident-manager can't say whether a report exists, the incident is skipped this round
  (better a minute later than twice).
- The Discord message is sent right after this loop stored the report, once. After a restart
  the report exists, so neither the investigation nor the message is repeated. (The price: a
  message lost to a restart in that split second is not sent again.)
- One loop per pod: the investigator runs as 1 replica. With 2, both loops could investigate the
  same incident at the same moment.

Read-only like the rest of the investigator: the only writes are the report (to
incident-manager) and the Discord message. It never changes anything in the cluster.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx2 as httpx

from app.collectors.incident import IncidentNotFound
from app.config import Settings
from app.llm.client import LlmSetup
from app.metrics import AUTO_INVESTIGATIONS, AUTO_LAST_ROUND, AUTO_ROUNDS
from app.notify import DiscordNotifier
from app.routes import Clients, investigate_and_store

logger = logging.getLogger(__name__)

PAID_PROVIDERS = {"anthropic"}


def auto_llm(settings: Settings, llm: LlmSetup) -> LlmSetup:
    """The AI set-up for automatic runs: the same, except that a PAID provider is switched off
    unless AUTO_INVESTIGATION_ALLOW_PAID_AI is true. The report then says the AI step was
    skipped and why. The free fake is used as configured."""
    if llm.provider in PAID_PROVIDERS and not settings.auto_investigation_allow_paid_ai:
        return LlmSetup(provider=llm.provider, model=llm.model, client=None, budget=llm.budget,
                        max_prompt_chars=llm.max_prompt_chars,
                        unavailable="automatic investigations don't use the paid AI "
                                    "(AUTO_INVESTIGATION_ALLOW_PAID_AI is false)")
    return llm


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass
class RoundResult:
    """What one round did, for logs and tests."""
    investigated: list[UUID] = field(default_factory=list)
    already_done: list[UUID] = field(default_factory=list)
    failed: list[UUID] = field(default_factory=list)
    gave_up: list[UUID] = field(default_factory=list)
    waiting: list[UUID] = field(default_factory=list)
    unknown: list[UUID] = field(default_factory=list)   # couldn't tell if a report exists


class AutoInvestigator:
    def __init__(self, settings: Settings, clients: Clients, llm: LlmSetup, notifier: DiscordNotifier,
                 *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.settings = settings
        self.clients = clients
        self.llm = auto_llm(settings, llm)
        self.notifier = notifier
        self.clock = clock
        self.sleep = sleep
        # In memory only: incidents finished by this process, and tries per incident.
        # (After a restart the stored reports tell what is done; tries start again at 0.)
        self.done: set[UUID] = set()
        self.attempts: dict[UUID, int] = {}

    # ---------------------------------------------------------------- the loop
    async def run_forever(self) -> None:
        logger.info("Automatic investigation on: every %ss, incidents %ss to %s min old, %s tries; "
                    "Discord %s; AI %s", self.settings.auto_poll_seconds, self.settings.auto_settle_seconds,
                    self.settings.auto_max_age_minutes, self.settings.auto_max_attempts,
                    "on" if self.notifier.enabled else "off (no DISCORD_WEBHOOK_URL)",
                    self.llm.provider if self.llm.client is not None else f"off ({self.llm.unavailable})")
        while True:
            try:
                await self.run_once()
                AUTO_ROUNDS.labels("ok").inc()
            except asyncio.CancelledError:
                raise
            except Exception as exc:   # noqa: BLE001 - one bad round must not end the loop
                AUTO_ROUNDS.labels("error").inc()
                logger.warning("Automatic investigation round failed: %s: %s", type(exc).__name__, exc)
            AUTO_LAST_ROUND.set(time.time())
            await self.sleep(self.settings.auto_poll_seconds)

    async def run_once(self) -> RoundResult:
        """One round. Raises if incident-manager can't be listed (the loop logs and retries)."""
        result = RoundResult()
        now = self.clock()
        settle = timedelta(seconds=self.settings.auto_settle_seconds)
        max_age = timedelta(minutes=self.settings.auto_max_age_minutes)
        candidates = await self._candidates()
        # Forget what is no longer open, so the in-memory sets don't grow forever.
        open_ids = {UUID(i["id"]) for i in candidates}
        self.done &= open_ids
        self.attempts = {k: v for k, v in self.attempts.items() if k in open_ids}

        for incident in sorted(candidates, key=lambda i: i["created_at"]):
            iid = UUID(incident["id"])
            age = now - _parse(incident["created_at"])
            if iid in self.done or age > max_age:
                continue
            if self.attempts.get(iid, 0) >= self.settings.auto_max_attempts:
                continue   # given up on; logged once when it happened
            if age < settle:
                result.waiting.append(iid)
                continue
            try:
                has_report = await self._has_report(iid)
            except httpx.HTTPError as exc:
                # Can't tell: skip it this round (better a minute late than investigated twice).
                result.unknown.append(iid)
                logger.warning("Could not check incident %s for an RCA report (%s): next round",
                               iid, type(exc).__name__, extra={"incident_id": str(iid)})
                continue
            if has_report:
                self.done.add(iid)
                result.already_done.append(iid)
                continue
            await self._investigate(iid, incident.get("title", ""), result)
        return result

    # ---------------------------------------------------------------- steps
    async def _candidates(self) -> list[dict]:
        """Open and acknowledged incidents opened by Alertmanager (manual ones are often tests)."""
        found: list[dict] = []
        for status in ("open", "acknowledged"):
            response = await self.clients.http.get(
                f"{self.settings.incident_manager_url}/incidents",
                params={"status": status, "source": "alertmanager", "limit": 200})
            response.raise_for_status()
            found.extend(response.json()["items"])
        return found

    async def _has_report(self, incident_id: UUID) -> bool:
        """True if incident-manager has an RCA report. Raises if it can't tell (skip this round)."""
        response = await self.clients.http.get(
            f"{self.settings.incident_manager_url}/incidents/{incident_id}/rca")
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def _investigate(self, incident_id: UUID, title: str, result: RoundResult) -> None:
        tries = self.attempts[incident_id] = self.attempts.get(incident_id, 0) + 1
        log = {"extra": {"incident_id": str(incident_id)}}
        why = None
        try:
            report = await investigate_and_store(incident_id, self.settings, self.clients, self.llm,
                                                 trigger="auto")
            if not report.stored:
                why = report.store_error
        except IncidentNotFound:
            why = "incident-manager no longer has the incident"
        except httpx.HTTPError as exc:
            why = f"incident-manager could not be read ({type(exc).__name__})"

        if why is None:
            self.done.add(incident_id)
            result.investigated.append(incident_id)
            AUTO_INVESTIGATIONS.labels("stored").inc()
            logger.info("Automatic investigation of incident %s stored: %s", incident_id,
                        report.summary, **log)
            try:
                await self.notifier.send(report, title)   # handles Discord errors itself
            except Exception as exc:   # noqa: BLE001 - a bug here must not affect investigations
                logger.error("Discord message for incident %s failed unexpectedly: %s",
                             incident_id, type(exc).__name__, **log)
            return

        if tries >= self.settings.auto_max_attempts:
            result.gave_up.append(incident_id)
            AUTO_INVESTIGATIONS.labels("gave_up").inc()
            logger.error("Automatic investigation of incident %s gave up after %s tries: %s",
                         incident_id, tries, why, **log)
        else:
            result.failed.append(incident_id)
            AUTO_INVESTIGATIONS.labels("failed").inc()
            logger.warning("Automatic investigation of incident %s failed (try %s of %s), "
                           "retrying next round: %s", incident_id, tries,
                           self.settings.auto_max_attempts, why, **log)
