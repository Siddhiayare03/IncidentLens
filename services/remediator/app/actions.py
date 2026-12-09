"""The action catalogue: the ONLY things the remediator can do, and when it suggests them.

Two actions, three targets. Each action is one Kubernetes API request, fully described here:
no shell, no free-form commands, nothing an RCA report or an AI answer could change.

  sync_app            PATCH the Argo CD Application <target> (namespace argocd) with an
                      `operation: sync`. Argo CD then applies what Git says: an image tag or a
                      setting changed by hand goes back to its Git value. Like the SYNC button.
  restart_deployment  PATCH the Deployment <target> (namespace incidentlens) with a new
                      `restartedAt` annotation on its pod template, as `kubectl rollout restart`
                      does. The rolling update starts the new pod BEFORE stopping the old one:
                      no downtime, even with one replica.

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

SYNC_USER = "incidentlens-remediator"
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
    """One Kubernetes API request: what the action sends, shown in full in dry-run reports."""
    method: Literal["PATCH"]
    path: str
    body: dict[str, Any]
    content_type: str = "application/merge-patch+json"

    def describe(self) -> dict[str, Any]:
        return {"method": self.method, "path": self.path, "content_type": self.content_type,
                "body": self.body}


def application_path(argocd_namespace: str, name: str) -> str:
    return f"/apis/argoproj.io/v1alpha1/namespaces/{argocd_namespace}/applications/{name}"


def deployment_path(namespace: str, name: str) -> str:
    return f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}"


def build_request(action: str, target: str, *, namespace: str, argocd_namespace: str,
                  revision: str | None, now_iso: str, remediation_id: int) -> ApiRequest:
    """The request for an allowlisted action. Raises ValueError for anything else."""
    if not allowed(action, target):
        raise ValueError(f"{action} on {target!r} is not on the allowlist")
    if action == "sync_app":
        return ApiRequest("PATCH", application_path(argocd_namespace, target), {
            "operation": {
                "initiatedBy": {"username": f"{SYNC_USER} (remediation #{remediation_id})"},
                "sync": {"revision": revision or "main"},
            }})
    return ApiRequest("PATCH", deployment_path(namespace, target), {
        "spec": {"template": {"metadata": {"annotations": {RESTART_ANNOTATION: now_iso}}}}})
