"""Entry point for the Remediator (C4, Phase 6.2).

Carries out APPROVED remediations from incident-manager: an allowlisted action (app/actions.py)
on an allowlisted target, after pre-checks, followed by a recovery check. Proposes fixes for
new RCA reports. A person approves every action; nothing here can approve.

Deliberately NO endpoint that triggers an action: the only way in is an approved record in
incident-manager, which only a person can create (with the approval token). The HTTP API is
health, metrics and the catalogue, all read-only. Guide: docs/remediation.md.

Run locally (from services/remediator), with port-forwards and `kubectl proxy` running:
    uvicorn app.main:app --port 8006 --reload
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import httpx2 as httpx
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.actions import ALLOWLIST, SUGGESTIONS
from app.argocd import ArgoCD
from app.clients import IncidentManager, Kube, kube_client_options
from app.config import Settings, get_settings
from app.executor import Executor
from app.logging_config import setup_logging
from app.loop import Remediator
from app.middleware import RequestMiddleware
from app.models import HealthResponse, ReadyResponse
from app.notify import DiscordNotifier
from app.tracing import configure_tracing, instrument_app

logger = logging.getLogger(__name__)
settings = get_settings()

setup_logging(settings.log_level, settings.log_format, settings.service_name)
configure_tracing(settings)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    timeout = httpx.Timeout(settings.http_timeout_seconds)
    async with (
        httpx.AsyncClient(timeout=timeout) as http,
        httpx.AsyncClient(timeout=timeout, **kube_client_options(settings.kubernetes_api_url)) as kube,
        httpx.AsyncClient(timeout=timeout, base_url=settings.argocd_url) as argocd,
    ):
        loop = start_loop(settings, http, kube, argocd)
        try:
            yield
        finally:
            if loop is not None:
                loop.cancel()
                with suppress(asyncio.CancelledError):
                    await loop


def start_loop(settings: Settings, http: httpx.AsyncClient, kube: httpx.AsyncClient,
               argocd: httpx.AsyncClient | None = None) -> asyncio.Task | None:
    if settings.remediator_token is None:
        logger.error("Remediator loop NOT started: REMEDIATOR_TOKEN is not set (docs/remediation.md)")
        return None
    if settings._discord_url_rejected:
        logger.warning("DISCORD_WEBHOOK_URL is not a Discord webhook URL: ignored, no Discord messages")
    if settings._argocd_token_rejected:
        logger.warning("ARGOCD_TOKEN is not an Argo CD token (expected a JWT): ignored, "
                       "sync_app will be refused. Recreate the Secret (docs/remediation.md)")
    if settings.remediation_mode == "execute":
        logger.warning("REMEDIATION_MODE=execute: approved remediations WILL change the cluster")
    im = IncidentManager(http, settings)
    notifier = DiscordNotifier(settings.discord_webhook_url, http)
    if settings.remediation_mode == "execute" and settings.argocd_token is None:
        logger.warning("ARGOCD_TOKEN is not set: sync_app will be refused (restarts still work)")
    argo = ArgoCD(argocd or http, settings)
    executor = Executor(settings, im, Kube(kube, settings), notifier, argo)
    return asyncio.create_task(Remediator(settings, im, executor, notifier).run_forever(),
                               name="remediator")


app = FastAPI(title="IncidentLens Remediator", version=settings.service_version, lifespan=lifespan)
app.add_middleware(RequestMiddleware)
instrument_app(app)


@app.get("/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    return HealthResponse(status="ok", service=settings.service_name, version=settings.service_version)


@app.get("/ready", response_model=ReadyResponse, tags=["health"])
def ready() -> ReadyResponse:
    """Always ready: if incident-manager or the API server is down, the loop simply waits."""
    return ReadyResponse(status="ready", service=settings.service_name)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/actions", tags=["catalogue"])
def actions() -> dict:
    """What this remediator can do, when it suggests it, and whether it acts or only reports."""
    return {
        "mode": settings.remediation_mode,
        # Whether the Argo CD account's token is set (never the token itself).
        "argocd_account_configured": settings.argocd_token is not None,
        "argocd_token_rejected": settings._argocd_token_rejected,
        "allowlist": {action: sorted(targets) for action, targets in ALLOWLIST.items()},
        "suggestions": {cause: {"action": action, "why": why}
                        for cause, (action, why) in SUGGESTIONS.items()},
    }
