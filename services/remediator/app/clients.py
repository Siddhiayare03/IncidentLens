"""The two APIs the remediator talks to.

IncidentManager: proposals, claims and results go through incident-manager, which keeps the
record and the audit log. The remediator's token can propose, claim and report; it cannot approve.

Kube: the Kubernetes API, with the pod's ServiceAccount token. The Role decides what works:
reads (get) of the three Deployments, their pods and the three Argo CD Applications, and
(C4b) `patch` on exactly those three Deployments, narrowed further by an admission policy to
the restart annotation. Nothing else, ever: no Secrets, no exec, no delete, no create, no
writes to Applications (syncs go through the Argo CD API, app/argocd.py).
"""

import ssl
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2 as httpx

from app.actions import ApiRequest, application_path, deployment_path
from app.config import SERVICE_ACCOUNT_DIR, Settings

# How the remediator signs its Kubernetes writes (managedFields "manager").
FIELD_MANAGER = "incidentlens-remediator"


class Conflict(Exception):
    """incident-manager refused a step (409): e.g. already claimed, approval expired."""


# ------------------------------------------------------------------ incident-manager
class IncidentManager:
    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self.http = http
        self.base = settings.incident_manager_url.rstrip("/")
        token = settings.remediator_token
        self.auth = {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}

    async def _get(self, path: str, **params) -> Any:
        response = await self.http.get(f"{self.base}{path}", params=params or None)
        response.raise_for_status()
        return response.json()

    async def active_incidents(self) -> list[dict]:
        items = []
        for status in ("open", "acknowledged"):
            items += (await self._get("/incidents", status=status, limit=200))["items"]
        return items

    async def incident(self, incident_id: UUID | str) -> dict:
        return await self._get(f"/incidents/{incident_id}")

    async def rca(self, incident_id: UUID | str) -> dict | None:
        response = await self.http.get(f"{self.base}/incidents/{incident_id}/rca")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def remediations_of(self, incident_id: UUID | str) -> list[dict]:
        return await self._get(f"/incidents/{incident_id}/remediations")

    async def remediations(self, *, statuses: list[str] | None = None, target: str | None = None,
                           limit: int = 200) -> list[dict]:
        params: list[tuple[str, Any]] = [("limit", limit)]
        params += [("status", s) for s in statuses or []]
        if target:
            params.append(("target", target))
        response = await self.http.get(f"{self.base}/remediations", params=params)
        response.raise_for_status()
        return response.json()

    async def _post(self, path: str, body: dict | None = None) -> dict:
        response = await self.http.post(f"{self.base}{path}", json=body, headers=self.auth)
        if response.status_code == 409:
            raise Conflict(response.json().get("detail", "conflict"))
        response.raise_for_status()
        return response.json()

    async def propose(self, incident_id: UUID | str, *, action: str, target: str, reason: str,
                      rca_id: int | None) -> dict:
        return await self._post(f"/incidents/{incident_id}/remediations", {
            "action": action, "target": target, "reason": reason[:2000], "rca_id": rca_id,
            "actor": "remediator"})

    async def claim(self, remediation_id: int) -> dict:
        return await self._post(f"/remediations/{remediation_id}/claim")

    async def report(self, remediation_id: int, outcome: str, summary: str, details: dict) -> dict:
        return await self._post(f"/remediations/{remediation_id}/result",
                                {"outcome": outcome, "summary": summary[:2000], "details": details})


# ------------------------------------------------------------------ Kubernetes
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


class Kube:
    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self.http = http
        self.namespace = settings.target_namespace
        self.argocd_namespace = settings.argocd_namespace

    async def _get(self, path: str, params: dict | None = None) -> dict | None:
        response = await self.http.get(path, params=params)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def application(self, name: str) -> dict | None:
        return await self._get(application_path(self.argocd_namespace, name))

    async def deployment(self, name: str) -> dict | None:
        return await self._get(deployment_path(self.namespace, name))

    async def pods_of(self, deployment: dict) -> list[dict]:
        labels = deployment.get("spec", {}).get("selector", {}).get("matchLabels", {})
        selector = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
        data = await self._get(f"/api/v1/namespaces/{self.namespace}/pods", {"labelSelector": selector})
        return (data or {}).get("items", [])

    async def send(self, request: ApiRequest) -> dict:
        """The action itself. Only ever called with a request from app/actions.py."""
        if request.api != "kubernetes":
            raise ValueError("not a Kubernetes request")
        # fieldManager names the writer in the object's managedFields, so
        # `kubectl get --show-managed-fields` shows "incidentlens-remediator"
        # instead of the HTTP library's name.
        response = await self.http.request(request.method, request.path, json=request.body,
                                           params={"fieldManager": FIELD_MANAGER},
                                           headers={"Content-Type": request.content_type})
        response.raise_for_status()
        return response.json()
