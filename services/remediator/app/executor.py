"""Run ONE approved remediation, from claim to report.

    claim (incident-manager, works once)
      -> pre-checks (app/checks.py)           any failed  -> report "refused", nothing changed
      -> REMEDIATION_MODE=dry-run             -> report "dry_run": the exact request it would send
      -> the action (ONE request, app/actions.py) error   -> report "failed"
      -> recovery check (up to VERIFY_TIMEOUT)    healthy -> "succeeded", else "failed"

Never a second attempt and never an automatic rollback: after a sync, "rolling back" would
mean putting the broken version back; a restart has nothing to roll back. A failure is
reported (incident timeline, Discord) and a person decides.

Whatever goes wrong after the claim, a result is reported, so a remediation is never left
"running" (incident-manager would mark it failed after 30 minutes anyway).
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2 as httpx

from app.actions import build_request
from app.argocd import ArgoCD
from app.checks import Check, common_checks, restart_checks, sync_checks, utc_now, verify_recovery
from app.clients import Conflict, IncidentManager, Kube
from app.config import Settings
from app.metrics import RECOVERY, RUNS
from app.notify import DiscordNotifier, describe, outcome_message

logger = logging.getLogger(__name__)


class Executor:
    def __init__(self, settings: Settings, im: IncidentManager, kube: Kube, notifier: DiscordNotifier,
                 argocd: ArgoCD | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self.im = im
        self.kube = kube
        self.argocd = argocd
        self.notifier = notifier
        self.sleep = sleep
        self.clock = clock

    async def run(self, approved: dict) -> str:
        """Returns the outcome: succeeded | failed | refused | dry_run | lost."""
        rid, action, target = approved["id"], approved["action"], approved["target"]
        try:
            r = await self.im.claim(rid)
        except Conflict as exc:
            # Expired, rejected meanwhile, or another remediator pod was faster: not ours.
            logger.info("Remediation #%s not started: %s", rid, exc)
            RUNS.labels(action, "lost").inc()
            return "lost"
        logger.info("Remediation #%s claimed: %s on %s (%s)", rid, action, target,
                    self.settings.remediation_mode, extra={"incident_id": str(r["incident_id"])})
        try:
            outcome, summary, details = await self._carry_out(r)
        except Exception as exc:   # a bug or an API surprise: report it, never leave it "running"
            logger.exception("Remediation #%s failed unexpectedly", rid)
            outcome, summary, details = "failed", f"unexpected error: {type(exc).__name__}", {}
        try:
            await self.im.report(rid, outcome, summary, details)
        except (httpx.HTTPError, Conflict) as exc:
            logger.error("Result of remediation #%s (%s) not stored: %s", rid, outcome, type(exc).__name__)
        RUNS.labels(action, outcome).inc()
        logger.info("Remediation #%s %s: %s", rid, outcome, summary,
                    extra={"incident_id": str(r["incident_id"])})
        await self.notifier.send(outcome_message(r, outcome, summary), f"remediation #{rid} {outcome}")
        return outcome

    async def _carry_out(self, r: dict) -> tuple[str, str, dict[str, Any]]:
        action, target = r["action"], r["target"]
        now = utc_now()
        incident = await self.im.incident(r["incident_id"])
        history = await self.im.remediations(limit=200)
        checks = common_checks(r, incident, history, now=now,
                               cooldown_minutes=self.settings.target_cooldown_minutes,
                               max_per_hour=self.settings.max_actions_per_hour)
        app = deployment = None
        if action == "sync_app":
            app = await self.kube.application(target)
            checks += sync_checks(app, target)
            if self.settings.remediation_mode == "execute":
                ready = self.argocd is not None and self.argocd.configured
                checks.append(Check("argocd_account", ready,
                                    "the Argo CD account token is configured" if ready else
                                    "ARGOCD_TOKEN is not set: the remediator can't ask Argo CD to sync "
                                    "(docs/remediation.md, 'Setup')"))
        else:
            deployment = await self.kube.deployment(target)
            pods = await self.kube.pods_of(deployment) if deployment else []
            checks += restart_checks(deployment, pods, target)
        details: dict[str, Any] = {"mode": self.settings.remediation_mode,
                                   "prechecks": [c.as_dict() for c in checks]}

        failed = [c for c in checks if not c.ok]
        if failed:
            return "refused", f"pre-check '{failed[0].name}' failed: {failed[0].detail}", details

        revision = (app or {}).get("spec", {}).get("source", {}).get("targetRevision")
        request = build_request(action, target, namespace=self.settings.target_namespace,
                                argocd_namespace=self.settings.argocd_namespace, revision=revision,
                                now_iso=now.isoformat(), remediation_id=r["id"])
        details["request"] = request.describe()
        if self.settings.remediation_mode != "execute":
            return ("dry_run", f"dry run: all {len(checks)} pre-checks passed; would "
                    f"{describe(action, target).replace('**', '')} ({request.method} {request.path}). "
                    "Nothing was changed.", details)

        if deployment is None:
            deployment = await self.kube.deployment(target)
        before = (deployment or {}).get("metadata", {}).get("generation")
        api = "Argo CD API" if request.api == "argocd" else "Kubernetes API"
        try:
            if request.api == "argocd":
                await self.argocd.send(request)
            else:
                await self.kube.send(request)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            hint = ""
            if code == 403:
                hint = (" (the Argo CD account does not allow it)" if request.api == "argocd"
                        else " (the Role or the admission policy does not allow it)")
            elif code == 401 and request.api == "argocd":
                hint = " (the Argo CD token is invalid or expired)"
            return "failed", f"the {api} refused the action: HTTP {code}{hint}", details
        except httpx.HTTPError as exc:
            return "failed", f"the {api} could not be reached ({type(exc).__name__})", details

        verification = await verify_recovery(
            self.kube, action, target, before_generation=before,
            timeout=self.settings.verify_timeout_seconds, poll=self.settings.verify_poll_seconds,
            sleep=self.sleep, clock=self.clock)
        details["verification"] = verification.as_dict()
        if verification.ok:
            RECOVERY.labels(action).observe(verification.seconds)
            return "succeeded", verification.detail, details
        return "failed", f"action sent, but {verification.detail}. A person should look now.", details
