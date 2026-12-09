"""Entry point for the Investigator (Phase 5).

Collects evidence about an incident from incident-manager, Prometheus, Loki, Tempo and the
Kubernetes API. Read-only: it never changes anything. Guide: docs/investigator.md.

Run locally (from services/investigator), with port-forwards and `kubectl proxy` running:
    uvicorn app.main:app --port 8005 --reload
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2 as httpx
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.collectors.kubernetes import kube_client_options
from app.config import get_settings
from app.logging_config import setup_logging
from app.middleware import RequestMiddleware
from app.models import HealthResponse, ReadyResponse
from app.routes import Clients, router
from app.tracing import configure_tracing, instrument_app

settings = get_settings()

setup_logging(settings.log_level, settings.log_format, settings.service_name)
configure_tracing(settings)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the HTTP clients once (connections are reused), close them on shutdown."""
    timeout = httpx.Timeout(settings.http_timeout_seconds)
    async with (
        httpx.AsyncClient(timeout=timeout) as http,
        httpx.AsyncClient(timeout=timeout, **kube_client_options(settings.kubernetes_api_url)) as kube,
    ):
        app.state.clients = Clients(http=http, kube=kube)
        yield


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
