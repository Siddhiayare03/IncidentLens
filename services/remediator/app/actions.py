"""The action catalogue: the ONLY things the remediator can do, and when it suggests them.

Two actions, three targets. Each action is ONE API request, fully described here: no shell,
no free-form commands, nothing an RCA report or an AI answer could change.

  sync_app            POST /api/v1/applications/<target>/sync to the Argo CD API, as the Argo CD
                      account `remediator`, whose Argo CD permissions allow ONLY `sync` on these
                      three apps (deploy/argocd/argocd-values.yaml). Argo CD then applies what Git
                      says: an image tag or a setting changed by hand goes back to its Git value.
                      Like the SYNC button. The account cannot change an app's settings, and the
                      remediator's Kubernetes Role can only READ Applications.
  restart_deployment  PATCH the Deployment <target> (namespace incidentlens) with a new
                      `restartedAt` annotation on its pod template, as `kubectl rollout restart`
                      does. The Role allows `patch` on exactly these three Deployments, and an
                      admission policy (deploy/policies/) rejects any other change the
                      remediator's ServiceAccount might send (an image, a command, a label...).

The allowlist is the same in incident-manager (app/remediations.py), which refuses anything
else at proposal time. Widening it is a code change in both places, reviewed in a pull request.
The Kubernetes Role (deploy/helm/values/remediator.yaml) names the same objects, so even a bug
here could not touch anything else.
"""

from dataclasses import dataclass
from typing import Any, Literal

ActionName = Literal["sync_app", "restart_deployment"]
TARGETS = frozenset({"orders", "payments", "inventory"})
ALLOWLIST: dict[str, frozenset[str]] = {"sync_app": TARGETS, "restart_deployment": TARGETS}

# Which RCA root cause suggests which fix. Everything else gets NO suggestion: an OOM, CPU
# shortage, traffic spike, chaos switch, bad release in Git or database trouble needs a change
# in Git or a person's judgement, not one of these two buttons.
SUGGESTIONS: dict[str, tuple[ActionName, str]] = {
    "bad_image": ("sync_app",
                  "the image differs from Git; syncing the app to Git restores the last good image"),
    "bad_config": ("sync_app",
                   "a setting differs from Git; syncing the app to Git restores the last good setting"),
    "dependency_unreachable": ("restart_deployment",
                               "fresh pods open new connections once the dependency is back"),
}

RESTART_ANNOTATION = "kubectl.kubernetes.io/restartedAt"


@dataclass(frozen=True)
class Suggestion:
    action: ActionName
    target: str
    reason: str


def allowed(action: str, target: str) -> bool:
    return target in ALLOWLIST.get(action, frozenset())


def suggest(rca: dict[str, Any], service: str) -> Suggestion | None:
    """The fix to propose for an RCA report (incident-manager's GET /incidents/{id}/rca), if any."""
    if rca.get("conclusion") != "root_cause":
        return None
    cause = rca.get("root_cause")
    if cause not in SUGGESTIONS or service not in TARGETS:
        return None
    action, why = SUGGESTIONS[cause]
    confidence = rca.get("confidence")
    conf = f" ({round(confidence * 100)} %)" if isinstance(confidence, (int, float)) else ""
    return Suggestion(action=action, target=service,
                      reason=f"RCA #{rca.get('id')}: {cause}{conf}; {why}")


@dataclass(frozen=True)
class ApiRequest:
    """One API request: what the action sends, shown in full in dry-run reports.

    `api` says where it goes: the Kubernetes API (ServiceAccount token) or the Argo CD API
    (the Argo CD account's token). Tokens are added by the client and are never part of this
    description, so they can't end up in a report, a log line or Discord.
    """
    api: Literal["kubernetes", "argocd"]
    method: Literal["PATCH", "POST"]
    path: str
    body: dict[str, Any]
    content_type: str = "application/merge-patch+json"

    def describe(self) -> dict[str, Any]:
        return {"api": self.api, "method": self.method, "path": self.path,
                "content_type": self.content_type, "body": self.body}


def application_path(argocd_namespace: str, name: str) -> str:
    return f"/apis/argoproj.io/v1alpha1/namespaces/{argocd_namespace}/applications/{name}"


def deployment_path(namespace: str, name: str) -> str:
    return f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}"


def sync_path(name: str) -> str:
    """Argo CD API: sync one Application (the account needs the `sync` permission on it)."""
    return f"/api/v1/applications/{name}/sync"


def build_request(action: str, target: str, *, namespace: str, argocd_namespace: str,
                  revision: str | None, now_iso: str, remediation_id: int) -> ApiRequest:
    """The request for an allowlisted action. Raises ValueError for anything else."""
    if not allowed(action, target):
        raise ValueError(f"{action} on {target!r} is not on the allowlist")
    if action == "sync_app":
        # Argo CD records the account (`remediator`) as the operation's initiator; the
        # remediation id is in the incident-manager audit log next to this request.
        # prune=False: a sync to Git never deletes resources on the remediator's behalf.
        return ApiRequest("argocd", "POST", sync_path(target), {
            "appNamespace": argocd_namespace,
            "revision": revision or "main",
            "prune": False,
            "dryRun": False,
        }, content_type="application/json")
    return ApiRequest("kubernetes", "PATCH", deployment_path(namespace, target), {
        "spec": {"template": {"metadata": {"annotations": {RESTART_ANNOTATION: now_iso}}}}})
