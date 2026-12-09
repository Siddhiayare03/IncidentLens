"""Kubernetes: the state of the service's pods, recent events, and what changed (rollouts).

Read-only: the investigator's ServiceAccount may only get/list pods, events, deployments,
replicasets and statefulsets in one namespace (deploy/helm/values/investigator.yaml).
No Secrets, no `exec`, no changes.

What it answers:
  workload  - are the wanted pods running and ready? Is a rollout stuck?
  pods      - waiting reasons (ImagePullBackOff, CrashLoopBackOff...), OOM kills, restarts
  events    - Kubernetes' own warnings (FailedScheduling, BackOff, Unhealthy...)
  rollouts  - each ReplicaSet is one version of a Deployment: when it was created, its image,
              and its settings. A new version just before the incident is a prime suspect;
              the difference from the previous version (image, environment) says what changed.
"""

import re
import ssl
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx

from app.collectors.base import CollectContext, message_template, parse_time
from app.config import SERVICE_ACCOUNT_DIR
from app.evidence import EvidenceDraft

# Environment values whose name looks secret are never copied into evidence (defence in depth:
# real secrets come from Secrets via valueFrom, which is never read).
SECRET_NAME = re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|credential|private)")
# Waiting reasons that mean "this container cannot start".
BAD_WAITING = {
    "ImagePullBackOff", "ErrImagePull", "InvalidImageName", "CrashLoopBackOff",
    "CreateContainerConfigError", "CreateContainerError", "RunContainerError",
}


class ServiceAccountAuth(httpx.Auth):
    """Adds the pod's ServiceAccount token. Read on every request: Kubernetes rotates it."""

    def __init__(self, token_path: Path) -> None:
        self.token_path = token_path

    def auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {self.token_path.read_text().strip()}"
        yield request


def kube_client_options(api_url: str) -> dict[str, Any]:
    """In a pod: the ServiceAccount token and the cluster CA. On a PC (`kubectl proxy`): nothing."""
    token = SERVICE_ACCOUNT_DIR / "token"
    if token.exists():
        context = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT_DIR / "ca.crt"))
        return {"base_url": api_url, "auth": ServiceAccountAuth(token), "verify": context}
    return {"base_url": api_url}


async def _get(ctx: CollectContext, path: str, params: dict | None = None) -> dict[str, Any] | None:
    """GET from the Kubernetes API. None when the object doesn't exist."""
    response = await ctx.kube.get(path, params=params)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def _in_window(ctx: CollectContext, when: datetime | None) -> bool:
    return when is not None and ctx.window.start <= when <= ctx.window.end


# ---------------------------------------------------------------- workload
def _workload_evidence(kind: str, obj: dict[str, Any], path: str) -> EvidenceDraft:
    spec, status = obj.get("spec", {}), obj.get("status", {})
    desired = spec.get("replicas", 1)
    ready = status.get("readyReplicas", 0)
    updated = status.get("updatedReplicas", 0)
    unavailable = status.get("unavailableReplicas", 0)
    conditions = {c["type"]: c for c in status.get("conditions", [])}
    progressing = conditions.get("Progressing", {})
    stuck = progressing.get("reason") == "ProgressDeadlineExceeded"
    images = [c["image"] for c in spec.get("template", {}).get("spec", {}).get("containers", [])]
    name = obj["metadata"]["name"]

    problems = []
    if ready < desired:
        problems.append(f"only {ready} of {desired} pods ready")
    if unavailable:
        problems.append(f"{unavailable} unavailable")
    if kind == "Deployment" and updated < desired:
        problems.append(f"only {updated} of {desired} pods on the newest version (rollout not finished)")
    if stuck:
        problems.append("rollout stuck (ProgressDeadlineExceeded)")
    summary = (f"{kind} {name}: " + ("; ".join(problems) if problems else f"{ready}/{desired} pods ready")
               + f". Image: {', '.join(images)}.")
    return EvidenceDraft(
        source="kubernetes", kind="k8s.workload", title=f"{name}: {kind} status",
        summary=summary, signal="abnormal" if problems else "normal", query=f"GET {path}",
        data={
            "kind": kind, "desired": desired, "ready": ready, "updated": updated,
            "unavailable": unavailable, "images": images,
            "conditions": {t: {"status": c.get("status"), "reason": c.get("reason"),
                               "message": c.get("message")} for t, c in conditions.items()},
        },
    )


# ---------------------------------------------------------------- pods
def _container_facts(ctx: CollectContext, status: dict[str, Any], init: bool) -> dict[str, Any]:
    state = status.get("state", {})
    last = status.get("lastState", {}).get("terminated")
    facts: dict[str, Any] = {
        "container": status["name"] + (" (init)" if init else ""),
        "image": status.get("image"),
        "ready": status.get("ready", False),
        "restarts": status.get("restartCount", 0),
    }
    if "waiting" in state:
        facts["waiting"] = state["waiting"].get("reason")
        facts["waiting_message"] = (state["waiting"].get("message") or "")[:300]
    if "terminated" in state:
        facts["terminated"] = state["terminated"].get("reason")
        facts["exit_code"] = state["terminated"].get("exitCode")
    if last:
        finished = parse_time(last.get("finishedAt"))
        facts["last_terminated"] = {
            "reason": last.get("reason"), "exit_code": last.get("exitCode"),
            "finished_at": last.get("finishedAt"), "in_window": _in_window(ctx, finished),
        }
    return facts


def _pods_evidence(ctx: CollectContext, pods: list[dict[str, Any]], path: str) -> EvidenceDraft:
    rows, problems = [], []
    for pod in pods:
        status = pod.get("status", {})
        containers = [_container_facts(ctx, c, init=True) for c in status.get("initContainerStatuses", [])
                      if not c.get("state", {}).get("terminated", {}).get("reason") == "Completed"]
        containers += [_container_facts(ctx, c, init=False) for c in status.get("containerStatuses", [])]
        name = pod["metadata"]["name"]
        rows.append({"pod": name, "phase": status.get("phase"), "created": pod["metadata"].get("creationTimestamp"),
                     "containers": containers})
        for c in containers:
            if c.get("waiting") in BAD_WAITING:
                problems.append(f"{name}/{c['container']} waiting: {c['waiting']}")
            last = c.get("last_terminated")
            if last and last["in_window"]:
                problems.append(f"{name}/{c['container']} restarted after {last['reason']} "
                                f"(exit code {last['exit_code']}, {c['restarts']} restarts in total)")
        if status.get("phase") == "Pending" and not any(c.get("waiting") for c in containers):
            problems.append(f"{name} is Pending")

    if not pods:
        summary, signal = f"No pods found for {ctx.service}.", "abnormal"
    elif problems:
        summary, signal = "; ".join(problems[:5]) + ".", "abnormal"
    else:
        summary, signal = f"{len(pods)} pod(s), all containers running, no restarts in the window.", "normal"
    return EvidenceDraft(source="kubernetes", kind="k8s.pods", title=f"{ctx.service}: pods",
                         summary=summary, signal=signal, query=f"GET {path}", data={"pods": rows})


# ---------------------------------------------------------------- events
def _belongs_to(service: str, name: str) -> bool:
    return name == service or name.startswith(f"{service}-")


def _events_evidence(ctx: CollectContext, events: list[dict[str, Any]], path: str) -> EvidenceDraft:
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for event in events:
        involved = event.get("involvedObject", {})
        if not _belongs_to(ctx.service, involved.get("name", "")):
            continue
        when = parse_time(event.get("lastTimestamp") or event.get("eventTime")
                          or event.get("metadata", {}).get("creationTimestamp"))
        if not _in_window(ctx, when):
            continue
        key = (event.get("type", "Normal"), event.get("reason", ""), message_template(event.get("message", "")))
        group = groups.setdefault(key, {"type": key[0], "reason": key[1], "message": event.get("message", "")[:300],
                                        "object": f"{involved.get('kind')}/{involved.get('name')}",
                                        "count": 0, "last_seen": when.isoformat()})
        group["count"] += event.get("count") or 1
        group["last_seen"] = max(group["last_seen"], when.isoformat())

    rows = sorted(groups.values(), key=lambda g: (g["type"] != "Warning", -g["count"]))
    warnings = [g for g in rows if g["type"] == "Warning"]
    if warnings:
        summary = "Warning events: " + "; ".join(
            f"{g['reason']} on {g['object']} ({g['count']}x): {g['message'][:120]}" for g in warnings[:3]) + "."
        signal = "abnormal"
    elif rows:
        summary = "Only normal events: " + ", ".join(sorted({g["reason"] for g in rows})) + "."
        signal = "info"
    else:
        summary, signal = f"No Kubernetes events for {ctx.service} in the window.", "normal"
    return EvidenceDraft(source="kubernetes", kind="k8s.events", title=f"{ctx.service}: Kubernetes events",
                         summary=summary, signal=signal, query=f"GET {path}", data={"events": rows[:20]})


# ---------------------------------------------------------------- rollouts
def _template_settings(rs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per container: image and plain environment values (secret-looking names hidden)."""
    settings = {}
    for c in rs.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
        env = {}
        for item in c.get("env", []):
            if "value" in item:
                env[item["name"]] = "<hidden>" if SECRET_NAME.search(item["name"]) else item["value"]
            else:
                env[item["name"]] = "<from a Secret or field>"
        settings[c["name"]] = {"image": c.get("image"), "env": env,
                               "resources": c.get("resources", {})}
    return settings


def _diff(old: dict[str, dict[str, Any]], new: dict[str, dict[str, Any]]) -> list[str]:
    """What changed between two versions, in words."""
    changes = []
    for name in sorted(old.keys() | new.keys()):
        if name not in old:
            changes.append(f"container {name} added")
            continue
        if name not in new:
            changes.append(f"container {name} removed")
            continue
        o, n = old[name], new[name]
        if o["image"] != n["image"]:
            changes.append(f"{name}: image {o['image']} -> {n['image']}")
        for key in sorted(o["env"].keys() | n["env"].keys()):
            before, after = o["env"].get(key), n["env"].get(key)
            if before != after:
                if before is None:
                    changes.append(f"{name}: env {key} added ({after})")
                elif after is None:
                    changes.append(f"{name}: env {key} removed (was {before})")
                else:
                    changes.append(f"{name}: env {key} {before} -> {after}")
        if o["resources"] != n["resources"]:
            changes.append(f"{name}: resources {o['resources']} -> {n['resources']}")
    return changes


def _rollouts_evidence(ctx: CollectContext, replicasets: list[dict[str, Any]], path: str) -> EvidenceDraft:
    """Every version created inside the window, and what changed compared with the one before.

    Not just the newest version: for a resolved incident, later deploys (the fix, CI) are newer
    than the version that caused it. Each version is compared with the one CREATED just before
    it, because a rollback re-uses an old ReplicaSet and only bumps its revision number.
    """
    versions = []
    for rs in replicasets:
        meta = rs["metadata"]
        versions.append({
            "revision": int(meta.get("annotations", {}).get("deployment.kubernetes.io/revision", 0)),
            "created": parse_time(meta.get("creationTimestamp")),
            "rs": rs,
        })

    by_creation = sorted((v for v in versions if v["created"] is not None), key=lambda v: v["created"])
    in_window = []
    for index, version in enumerate(by_creation):
        if not _in_window(ctx, version["created"]):
            continue
        before = by_creation[index - 1]["rs"] if index > 0 else None
        rs = version["rs"]
        in_window.append({
            "revision": version["revision"], "replicaset": rs["metadata"]["name"],
            "created": rs["metadata"].get("creationTimestamp"),
            "images": [c["image"] for c in _template_settings(rs).values()],
            "changes": _diff(_template_settings(before), _template_settings(rs)) if before else [],
        })

    history = []
    for version in sorted(versions, key=lambda v: v["revision"], reverse=True)[:5]:
        rs = version["rs"]
        history.append({
            "revision": version["revision"], "replicaset": rs["metadata"]["name"],
            "created": rs["metadata"].get("creationTimestamp"),
            "pods": rs.get("status", {}).get("replicas", 0),
            "ready": rs.get("status", {}).get("readyReplicas", 0),
            "images": [c["image"] for c in _template_settings(rs).values()],
            "created_in_window": _in_window(ctx, version["created"]),
        })

    changes = [change for rollout in in_window for change in rollout["changes"]]
    if in_window:
        described = "; ".join(
            f"revision {r['revision']} at {r['created']}: "
            + ("; ".join(r["changes"]) if r["changes"] else "no image or environment change (e.g. a restart)")
            for r in in_window[:3])
        summary = f"{len(in_window)} new version(s) created inside the investigation window. {described}."
        signal = "abnormal"
    elif history:
        newest = history[0]
        summary = (f"Newest version: revision {newest['revision']}, created {newest['created']}. "
                   f"No new version was created during the incident.")
        signal = "normal"
    else:
        summary, signal = "No rollout history (not a Deployment).", "info"
    return EvidenceDraft(source="kubernetes", kind="k8s.rollouts", title=f"{ctx.service}: rollout history",
                         summary=summary[:1000], signal=signal, query=f"GET {path}",
                         data={"history": history, "rollouts_in_window": in_window, "changes_in_window": changes})


# ---------------------------------------------------------------- collect
async def collect(ctx: CollectContext) -> list[EvidenceDraft]:
    ns, svc = ctx.namespace, ctx.service
    selector = {"labelSelector": f"app.kubernetes.io/name={svc}"}
    drafts: list[EvidenceDraft] = []

    for kind, path in (("Deployment", f"/apis/apps/v1/namespaces/{ns}/deployments/{svc}"),
                       ("StatefulSet", f"/apis/apps/v1/namespaces/{ns}/statefulsets/{svc}")):
        obj = await _get(ctx, path)
        if obj is not None:
            drafts.append(_workload_evidence(kind, obj, path))
            break
    is_deployment = bool(drafts) and drafts[0].data["kind"] == "Deployment"

    pods_path = f"/api/v1/namespaces/{ns}/pods"
    pods = (await _get(ctx, pods_path, selector) or {}).get("items", [])
    drafts.append(_pods_evidence(ctx, pods, f"{pods_path}?labelSelector={selector['labelSelector']}"))

    events_path = f"/api/v1/namespaces/{ns}/events"
    events = (await _get(ctx, events_path) or {}).get("items", [])
    drafts.append(_events_evidence(ctx, events, events_path))

    if is_deployment:
        rs_path = f"/apis/apps/v1/namespaces/{ns}/replicasets"
        replicasets = (await _get(ctx, rs_path, selector) or {}).get("items", [])
        drafts.append(_rollouts_evidence(ctx, replicasets, f"{rs_path}?labelSelector={selector['labelSelector']}"))
    return drafts
