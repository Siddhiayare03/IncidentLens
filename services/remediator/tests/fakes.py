"""A fake incident-manager, a fake Kubernetes API and a fake Discord, behind httpx.MockTransport.

Every request is recorded, so tests can check exactly what the remediator sent (for example:
"no PATCH at all in dry-run mode").
"""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import httpx2 as httpx

from app.config import Settings

NOW = datetime.now(timezone.utc)
INCIDENT_ID = "7d508c4c-d904-4cc5-a39e-2aef44c1ef73"
TOKEN = "test-remediator-token-0123456789"
DISCORD = "https://discord.com/api/webhooks/123/secret-part"
ARGO_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJyZW1lZGlhdG9yOmFwaUtleSJ9.test-signature_0123"  # JWT-shaped, fake


def iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def settings(**overrides) -> Settings:
    values = {"incident_manager_url": "http://im", "kubernetes_api_url": "http://kube",
              "remediator_token": TOKEN, "discord_webhook_url": DISCORD, "verify_poll_seconds": 1,
              "argocd_url": "http://argocd", "argocd_token": ARGO_TOKEN,
              "verify_timeout_seconds": 30}
    values.update(overrides)
    return Settings(**values)


def deployment(name="orders", *, generation=5, observed=5, ready=1, updated=1) -> dict:
    return {"metadata": {"name": name, "generation": generation},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app.kubernetes.io/name": name}}},
            "status": {"observedGeneration": observed, "replicas": 1, "readyReplicas": ready,
                       "updatedReplicas": updated, "availableReplicas": ready}}


def pod(name="orders-abc", waiting: str | None = None) -> dict:
    state = {"waiting": {"reason": waiting}} if waiting else {"running": {}}
    return {"metadata": {"name": name}, "status": {"containerStatuses": [{"name": "app", "state": state}]}}


def application(name="orders", sync="OutOfSync", health="Degraded", phase=None) -> dict:
    app = {"metadata": {"name": name},
           "spec": {"source": {"targetRevision": "main"}},
           "status": {"sync": {"status": sync}, "health": {"status": health}}}
    if phase:
        app["status"]["operationState"] = {"phase": phase}
    return app


class World:
    """The state behind the fakes. Tests change it; the remediator sees it through HTTP."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        # incident-manager
        self.incidents = {INCIDENT_ID: {"id": INCIDENT_ID, "service": "orders", "status": "open",
                                        "title": "orders: container image cannot be pulled",
                                        "created_at": iso(NOW - timedelta(minutes=5))}}
        self.rcas = {INCIDENT_ID: {"id": 41, "incident_id": INCIDENT_ID, "conclusion": "root_cause",
                                   "root_cause": "bad_image", "confidence": 0.9}}
        self.remediations: list[dict] = []
        self.claim_conflict = False
        self.im_down = False
        # Kubernetes
        self.apps = {"orders": application()}
        self.deployments = {"orders": deployment(), "payments": deployment("payments"),
                            "inventory": deployment("inventory")}
        self.pods = {"orders": [pod("orders-new", "ImagePullBackOff"), pod("orders-old")]}
        self.patch_status = 200
        self.argocd_status = 200            # the Argo CD API's answer to a sync
        self.heal_after_polls: int | None = 2   # after a PATCH, healthy after this many GETs
        self._polls_since_patch: int | None = None
        # Discord
        self.discord: list[dict] = []
        self.discord_status = 204

    # ---- helpers for tests
    def add_remediation(self, status="approved", action="sync_app", target="orders", rid=None, **extra) -> dict:
        r = {"id": rid or len(self.remediations) + 1, "incident_id": INCIDENT_ID, "action": action,
             "target": target, "status": status, "source": "manual", "reason": "test",
             "claimed_at": None, **extra}
        self.remediations.append(r)
        return r

    def sent(self, method: str, host: str = "kube") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.host == host]

    def client(self, base_url: str = "") -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle), base_url=base_url)

    def argocd_client(self) -> httpx.AsyncClient:
        return self.client("http://argocd")

    def kube_client(self) -> httpx.AsyncClient:
        """Like the real one: relative API paths on the API server's address."""
        return self.client("http://kube")

    # ---- the fakes
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.url.host
        if host == "im":
            return self._incident_manager(request)
        if host == "kube":
            return self._kube(request)
        if host == "argocd":
            return self._argocd(request)
        if host == "discord.com":
            self.discord.append(json.loads(request.content))
            return httpx.Response(self.discord_status)
        return httpx.Response(599)

    def _incident_manager(self, request: httpx.Request) -> httpx.Response:
        if self.im_down:
            return httpx.Response(503)
        path, method = request.url.path, request.method
        authorized = request.headers.get("Authorization") == f"Bearer {TOKEN}"
        parts = path.strip("/").split("/")
        if method == "GET" and path == "/incidents":
            status = request.url.params.get("status")
            items = [i for i in self.incidents.values() if i["status"] == status]
            return httpx.Response(200, json={"items": items, "total": len(items)})
        if method == "GET" and len(parts) == 2 and parts[0] == "incidents":
            return httpx.Response(200, json=self.incidents[parts[1]])
        if method == "GET" and path.endswith("/rca"):
            rca = self.rcas.get(parts[1])
            return httpx.Response(200, json=rca) if rca else httpx.Response(404)
        if method == "GET" and path.endswith("/remediations") and parts[0] == "incidents":
            return httpx.Response(200, json=[r for r in self.remediations if r["incident_id"] == parts[1]])
        if method == "GET" and path == "/remediations":
            wanted = request.url.params.get_list("status")
            return httpx.Response(200, json=[deepcopy(r) for r in reversed(self.remediations)
                                             if not wanted or r["status"] in wanted])
        if not authorized:
            return httpx.Response(401)
        if method == "POST" and path.endswith("/remediations"):
            body = json.loads(request.content)
            if any(r["status"] in ("proposed", "approved", "running") and r["action"] == body["action"]
                   and r["target"] == body["target"] for r in self.remediations):
                return httpx.Response(409, json={"detail": "already in progress"})
            r = self.add_remediation(status="proposed", action=body["action"], target=body["target"],
                                     source="auto", reason=body["reason"], rca_id=body["rca_id"])
            return httpx.Response(201, json=r)
        if method == "POST" and path.endswith("/claim"):
            r = self._find(int(parts[1]))
            if self.claim_conflict or r["status"] != "approved":
                return httpx.Response(409, json={"detail": f"remediation is {r['status']}"})
            r.update(status="running", claimed_at=iso(datetime.now(timezone.utc)))
            return httpx.Response(200, json=r)
        if method == "POST" and path.endswith("/result"):
            r = self._find(int(parts[1]))
            body = json.loads(request.content)
            r.update(status=body["outcome"], outcome_summary=body["summary"], outcome=body["details"])
            return httpx.Response(200, json=r)
        return httpx.Response(404)

    def _find(self, rid: int) -> dict:
        return next(r for r in self.remediations if r["id"] == rid)

    def _kube(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        name = path.rstrip("/").split("/")[-1]
        if method == "PATCH":
            if self.patch_status != 200:
                return httpx.Response(self.patch_status, json={"message": "forbidden"})
            self._polls_since_patch = 0
            return httpx.Response(200, json={})
        if self._polls_since_patch is not None and method == "GET" and "/deployments/" in path:
            self._polls_since_patch += 1
            if self.heal_after_polls is not None and self._polls_since_patch >= self.heal_after_polls:
                self._heal()
        if "/applications/" in path:
            app = self.apps.get(name)
            return httpx.Response(200, json=app) if app else httpx.Response(404)
        if "/deployments/" in path:
            d = self.deployments.get(name)
            return httpx.Response(200, json=d) if d else httpx.Response(404)
        if path.endswith("/pods"):
            selector = request.url.params.get("labelSelector", "")
            target = selector.split("=")[-1]
            return httpx.Response(200, json={"items": self.pods.get(target, [pod(f"{target}-ok")])})
        return httpx.Response(404)

    def _argocd(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") != f"Bearer {ARGO_TOKEN}":
            return httpx.Response(401, json={"message": "invalid session"})
        if self.argocd_status != 200:
            return httpx.Response(self.argocd_status, json={"message": "permission denied"})
        if request.method == "POST" and request.url.path.endswith("/sync"):
            self._polls_since_patch = 0
            return httpx.Response(200, json={"metadata": {"name": request.url.path.split("/")[-2]}})
        return httpx.Response(404)

    def _heal(self) -> None:
        for name, d in self.deployments.items():
            d["metadata"]["generation"] += 1
            d["status"]["observedGeneration"] = d["metadata"]["generation"]
        self.pods = {name: [pod(f"{name}-healthy")] for name in self.deployments}
        for app in self.apps.values():
            app["status"]["sync"]["status"] = "Synced"
            app["status"]["health"]["status"] = "Healthy"
        self._polls_since_patch = None
