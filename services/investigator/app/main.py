"""Entry point for the Investigator (Phase 5).

Collects evidence about an incident from incident-manager, Prometheus, Loki, Tempo and the
Kubernetes API, and writes an RCA report (rules first; optionally an AI second opinion,
LLM_PROVIDER). Read-only towards the cluster. Guide: docs/investigator.md.

Run locally (from services/investigator), with port-forwards and `kubectl proxy` running:
    uvicorn app.main:app --port 8005 --reload
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import httpx2 as httpx
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.auto import AutoInvestigator
from app.collectors.kubernetes import kube_client_options
from app.config import Settings, get_settings
from app.llm.client import build_llm
from app.logging_config import setup_logging
from app.middleware import RequestMiddleware
from app.models import HealthResponse, ReadyResponse
from app.notify import DiscordNotifier
from app.routes import Clients, router
from app.tracing import configure_tracing, instrument_app

logger = logging.getLogger(__name__)
settings = get_settings()

setup_logging(settings.log_level, settings.log_format, settings.service_name)
configure_tracing(settings)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the HTTP clients and the AI set-up once, close them on shutdown."""
    timeout = httpx.Timeout(settings.http_timeout_seconds)
    llm = build_llm(settings)
    async with (
        httpx.AsyncClient(timeout=timeout) as http,
        httpx.AsyncClient(timeout=timeout, **kube_client_options(settings.kubernetes_api_url)) as kube,
    ):
        app.state.clients = Clients(http=http, kube=kube)
        app.state.llm = llm
        loop = start_auto_investigation(settings, app.state.clients, llm)
        try:
            yield
        finally:
            if loop is not None:
                loop.cancel()
                with suppress(asyncio.CancelledError):
                    await loop
            await llm.aclose()


def start_auto_investigation(settings: Settings, clients: Clients, llm) -> asyncio.Task | None:
    """Start the 5.4 loop (app/auto.py) in the background, if it is switched on and can work."""
    if not settings.auto_investigation_enabled:
        logger.info("Automatic investigation is off (AUTO_INVESTIGATION_ENABLED=false)")
        return None
    if settings.rca_token is None:
        # Without storing reports there is no record of what was investigated: every round
        # would investigate (and post to Discord) again. So: don't start.
        logger.error("Automatic investigation NOT started: RCA_TOKEN is not set")
        return None
    if settings._discord_url_rejected:
        logger.warning("DISCORD_WEBHOOK_URL is not a Discord webhook URL "
                       "(https://discord.com/api/webhooks/...): ignored, no Discord messages")
    notifier = DiscordNotifier(settings.discord_webhook_url, clients.http)
    return asyncio.create_task(AutoInvestigator(settings, clients, llm, notifier).run_forever(),
                               name="auto-investigation")


app = FastAPI(
    title="IncidentLens Investigator",
    version=settings.service_version,
    lifespan=lifespan,
)
app.add_middleware(RequestMiddleware)
app.include_router(router)
instrument_app(app)


@app.get("/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    """Liveness check: returns 200 when the service process is up."""
    return HealthResponse(status="ok", service=settings.service_name, version=settings.service_version)


@app.get("/ready", response_model=ReadyResponse, tags=["health"])
def ready() -> ReadyResponse:
    """Readiness check.

    Deliberately does NOT check Prometheus, Loki or the others: if one is down, the
    investigator still works (that source is reported missing), and taking it out of
    service would make things worse exactly when an incident is happening.
    """
    return ReadyResponse(status="ready", service=settings.service_name)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    """Prometheus scrape endpoint."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
