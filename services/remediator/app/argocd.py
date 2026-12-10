"""The Argo CD API, for exactly one call: sync an allowlisted Application to Git.

The token belongs to the Argo CD account `remediator` (deploy/argocd/argocd-values.yaml). Its
Argo CD permissions allow only the `sync` action on incidentlens/orders, payments and inventory:
it can't change an app's settings, create or delete apps, sync any other app, or read
anything. Argo CD itself enforces that, whatever this code sends.

The token is added to the request here and nowhere else: it is never part of a report,
a log line or a Discord message.
"""

import httpx2 as httpx

from app.actions import ApiRequest
from app.config import Settings


class ArgoCD:
    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self.http = http
        token = settings.argocd_token
        self._auth = {"Authorization": f"Bearer {token.get_secret_value()}"} if token else None

    @property
    def configured(self) -> bool:
        return self._auth is not None

    async def send(self, request: ApiRequest) -> dict:
        """The sync itself. Only ever called with a request from app/actions.py."""
        if request.api != "argocd" or request.method != "POST" or not request.path.endswith("/sync"):
            raise ValueError("the Argo CD client only sends sync requests")
        if self._auth is None:
            raise RuntimeError("ARGOCD_TOKEN is not set")
        response = await self.http.post(request.path, json=request.body,
                                         headers={**self._auth, "Content-Type": request.content_type})
        response.raise_for_status()
        return response.json()
