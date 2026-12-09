"""The remediator's loop: every POLL_SECONDS, two jobs.

1. Propose (AUTO_PROPOSE): for each active incident with an RCA report whose root cause has a
   fix in the catalogue (app/actions.py, SUGGESTIONS), propose it once to incident-manager and
   post it to Discord. A proposal is only a suggestion: a person approves or rejects it.
2. Run: for each APPROVED remediation, the executor (app/executor.py) claims it and carries it
   out (or, in dry-run mode, only checks and reports).

Same pattern as the investigator's automatic investigation (5.4): pull, not push. Nobody can
make the remediator act by calling it; it only acts on approved records in incident-manager.
One incident's problem never stops the round for the others.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx2 as httpx

from app.actions import suggest
from app.checks import utc_now
from app.clients import Conflict, IncidentManager
from app.config import Settings
from app.executor import Executor
from app.metrics import LAST_ROUND, PROPOSALS, ROUNDS
from app.notify import DiscordNotifier, proposal_message

logger = logging.getLogger(__name__)


@dataclass
class RoundResult:
    proposed: list[int] = field(default_factory=list)      # remediation ids
    outcomes: dict[int, str] = field(default_factory=dict)  # remediation id -> outcome
    errors: list[str] = field(default_factory=list)


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class Remediator:
    def __init__(self, settings: Settings, im: IncidentManager, executor: Executor,
                 notifier: DiscordNotifier) -> None:
        self.settings = settings
        self.im = im
        self.executor = executor
        self.notifier = notifier

    async def run_forever(self) -> None:
        logger.info("Remediator started: mode %s, every %.0f s, automatic proposals %s",
                    self.settings.remediation_mode, self.settings.poll_seconds,
                    "on" if self.settings.auto_propose else "off")
        while True:
            try:
                await self.run_once()
                ROUNDS.labels("ok").inc()
            except Exception:   # incident-manager down, a bug: log, try again next round
                logger.exception("Remediator round failed")
                ROUNDS.labels("error").inc()
            LAST_ROUND.set(time.time())
            await asyncio.sleep(self.settings.poll_seconds)

    async def run_once(self) -> RoundResult:
        result = RoundResult()
        if self.settings.auto_propose:
            await self._propose_new(result)
        for r in await self.im.remediations(statuses=["approved"]):
            result.outcomes[r["id"]] = await self.executor.run(r)
        return result

    async def _propose_new(self, result: RoundResult) -> None:
        now = utc_now()
        max_age = timedelta(minutes=self.settings.propose_max_age_minutes)
        for incident in await self.im.active_incidents():
            try:
                if now - _parse(incident["created_at"]) > max_age:
                    continue
                await self._propose_for(incident, result)
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                result.errors.append(f"{incident['id']}: {type(exc).__name__}")
                PROPOSALS.labels("failed").inc()
                logger.warning("Proposal for incident %s failed: %s", incident["id"], type(exc).__name__,
                               extra={"incident_id": incident["id"]})

    async def _propose_for(self, incident: dict, result: RoundResult) -> None:
        rca = await self.im.rca(incident["id"])
        if rca is None:
            return
        suggestion = suggest(rca, incident["service"])
        if suggestion is None:
            return
        # Once per incident and fix: an earlier automatic proposal (whatever became of it, even
        # rejected or failed) means no new one. A person can still propose again by hand.
        existing = await self.im.remediations_of(incident["id"])
        if any(r["source"] == "auto" and r["action"] == suggestion.action
               and r["target"] == suggestion.target for r in existing):
            return
        try:
            r = await self.im.propose(incident["id"], action=suggestion.action, target=suggestion.target,
                                      reason=suggestion.reason, rca_id=rca.get("id"))
        except Conflict:
            PROPOSALS.labels("duplicate").inc()   # one by hand is already in progress
            return
        PROPOSALS.labels("proposed").inc()
        result.proposed.append(r["id"])
        logger.info("Proposed remediation #%s: %s on %s", r["id"], r["action"], r["target"],
                    extra={"incident_id": incident["id"]})
        await self.notifier.send(proposal_message(r, incident["title"], self.settings.remediation_mode),
                                 f"proposal #{r['id']}")
