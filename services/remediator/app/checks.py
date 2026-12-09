"""Pre-checks (before an action) and the recovery check (after it).

Every check is a named yes/no with a sentence saying why, so the report and the audit log
show exactly what was looked at. One failed pre-check = the action is REFUSED: nothing is
changed, the remediation ends as "refused" with the reason.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.actions import allowed
from app.clients import Kube

ACTIVE_INCIDENT = ("open", "acknowledged")
# Waiting reasons that a restart cannot fix: the image itself is wrong.
IMAGE_WAITING = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName"}
# Waiting reasons that mean "this pod cannot start" (for the recovery check).
BAD_WAITING = IMAGE_WAITING | {"CrashLoopBackOff", "CreateContainerConfigError",
                               "CreateContainerError", "RunContainerError"}
# Outcomes that changed (or may have changed) the cluster: they count for the safety limits.
# dry_run and refused changed nothing.
ACTED = ("running", "succeeded", "failed")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


# ------------------------------------------------------------------ pre-checks: common
def common_checks(remediation: dict, incident: dict, history: list[dict], *, now: datetime,
                  cooldown_minutes: int, max_per_hour: int) -> list[Check]:
    """history: the remediations incident-manager knows (newest first), all targets."""
    action, target = remediation["action"], remediation["target"]
    checks = [
        Check("allowlisted", allowed(action, target),
              f"{action} on {target} is on the allowlist" if allowed(action, target)
              else f"{action} on {target!r} is NOT on the allowlist"),
        Check("incident_active", incident.get("status") in ACTIVE_INCIDENT,
              f"the incident is {incident.get('status')}"),
    ]
    others = [r for r in history if r["id"] != remediation["id"] and r["status"] in ACTED]

    def started(r: dict) -> datetime | None:
        return _parse(r.get("claimed_at"))

    recent_on_target = [r for r in others if r["target"] == target and started(r)
                        and now - started(r) < timedelta(minutes=cooldown_minutes)]
    checks.append(Check(
        "target_cooldown", not recent_on_target,
        f"no other action on {target} in the last {cooldown_minutes} min" if not recent_on_target
        else f"remediation #{recent_on_target[0]['id']} acted on {target} less than "
             f"{cooldown_minutes} min ago: wait, or look at why the first one did not help"))
    last_hour = [r for r in others if started(r) and now - started(r) < timedelta(hours=1)]
    checks.append(Check(
        "hourly_limit", len(last_hour) < max_per_hour,
        f"{len(last_hour)} action(s) in the last hour (limit {max_per_hour})"))
    return checks


# ------------------------------------------------------------------ pre-checks: per action
def sync_checks(app: dict | None, target: str) -> list[Check]:
    if app is None:
        return [Check("app_exists", False, f"no Argo CD Application named {target}")]
    status = app.get("status", {})
    sync = status.get("sync", {}).get("status", "Unknown")
    phase = (status.get("operationState") or {}).get("phase")
    revision = app.get("spec", {}).get("source", {}).get("targetRevision")
    return [
        Check("app_exists", True, f"Argo CD Application {target} found (Git revision {revision})"),
        Check("app_out_of_sync", sync == "OutOfSync",
              f"{target} is OutOfSync with Git: a sync restores the Git version" if sync == "OutOfSync"
              else f"{target} is {sync}: nothing differs from Git, so a sync changes nothing. If Git "
                   "itself holds the bad change, the fix is to revert that commit (a person's decision)"),
        Check("no_operation_running", phase != "Running",
              "no Argo CD operation is running" if phase != "Running"
              else "an Argo CD operation is already running on this app"),
    ]


def _container_states(pods: list[dict]) -> list[tuple[str, str | None]]:
    """(pod name, waiting reason or None) for every container."""
    out = []
    for pod in pods:
        name = pod.get("metadata", {}).get("name", "?")
        for status in pod.get("status", {}).get("containerStatuses", []) or []:
            out.append((name, (status.get("state", {}).get("waiting") or {}).get("reason")))
    return out


def rollout_state(deployment: dict) -> tuple[bool, str]:
    """(finished, description): has the Deployment's latest rollout completed?"""
    spec, status = deployment.get("spec", {}), deployment.get("status", {})
    wanted = spec.get("replicas", 1)
    generation, observed = deployment.get("metadata", {}).get("generation"), status.get("observedGeneration")
    updated, ready = status.get("updatedReplicas", 0), status.get("readyReplicas", 0)
    available, total = status.get("availableReplicas", 0), status.get("replicas", 0)
    finished = (observed is not None and generation is not None and observed >= generation
                and updated == wanted and ready == wanted and available == wanted and total == wanted)
    return finished, (f"{ready}/{wanted} ready, {updated} updated, {total} in total "
                      f"(generation {observed}/{generation})")


def restart_checks(deployment: dict | None, pods: list[dict], target: str) -> list[Check]:
    if deployment is None:
        return [Check("deployment_exists", False, f"no Deployment named {target}")]
    finished, state = rollout_state(deployment)
    image_trouble = [f"{pod}: {reason}" for pod, reason in _container_states(pods) if reason in IMAGE_WAITING]
    return [
        Check("deployment_exists", True, f"Deployment {target} found"),
        Check("no_rollout_in_progress", finished,
              f"the last rollout is complete ({state})" if finished
              else f"a rollout is still in progress ({state}): a restart would pile onto it"),
        Check("not_an_image_problem", not image_trouble,
              "no pod is waiting for its image" if not image_trouble
              else f"{'; '.join(image_trouble)}: a restart cannot fix a bad image (sync_app can)"),
    ]


# ------------------------------------------------------------------ recovery check
@dataclass
class Verification:
    ok: bool
    detail: str
    seconds: float
    observations: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


async def verify_recovery(kube: Kube, action: str, target: str, *, before_generation: int | None,
                          timeout: float, poll: float,
                          sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                          clock: Callable[[], float] = time.monotonic) -> Verification:
    """Wait until the workload is healthy again: rollout finished, no pod stuck, and for a sync
    the Argo CD app Synced and Healthy. Gives up after `timeout` seconds (not a rollback: a
    person decides what to do next)."""
    start = clock()
    observations: list[str] = []
    last = "nothing observed yet"
    while True:
        deployment = await kube.deployment(target)
        if deployment is None:
            last = f"Deployment {target} not found"
        else:
            finished, state = rollout_state(deployment)
            generation = deployment.get("metadata", {}).get("generation")
            moved_on = before_generation is None or (generation or 0) > before_generation \
                or action == "sync_app"
            stuck = [f"{pod}: {reason}" for pod, reason in _container_states(await kube.pods_of(deployment))
                     if reason in BAD_WAITING]
            parts = [f"rollout {state}"] + ([f"stuck: {'; '.join(stuck)}"] if stuck else [])
            healthy = finished and moved_on and not stuck
            if action == "sync_app":
                app = await kube.application(target) or {}
                sync = app.get("status", {}).get("sync", {}).get("status", "Unknown")
                health = app.get("status", {}).get("health", {}).get("status", "Unknown")
                parts.append(f"Argo CD {sync}/{health}")
                healthy = healthy and sync == "Synced" and health == "Healthy"
            last = "; ".join(parts)
            if healthy:
                elapsed = round(clock() - start, 1)
                observations.append(f"+{elapsed}s {last}")
                return Verification(True, f"recovered after {elapsed} s: {last}", elapsed, observations)
        elapsed = round(clock() - start, 1)
        if not observations or observations[-1].split(" ", 1)[1] != last:
            observations.append(f"+{elapsed}s {last}")
        if elapsed >= timeout:
            return Verification(False, f"not recovered after {timeout:.0f} s: {last}", elapsed,
                                observations[-20:])
        await sleep(poll)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
