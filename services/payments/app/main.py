"""Entry point for the Payments Service.

Run locally (from services/payments):
    uvicorn app.main:app --port 8002 --reload
"""

import logging

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.config import get_settings
from app.metrics import MetricsMiddleware
from app.models import HealthResponse, ReadyResponse
from app.routes import router

settings = get_settings()

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)

app = FastAPI(
    title="IncidentLens Payments Service",
    version=settings.service_version,
)
app.add_middleware(MetricsMiddleware)
app.include_router(router)


@app.get("/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    """Liveness check: returns 200 when the service process is up."""
    return HealthResponse(
        status="ok",
        service=settings.service_name,
        version=settings.service_version,
    )


@app.get("/ready", response_model=ReadyResponse, tags=["health"])
def ready() -> ReadyResponse:
    """Readiness check: returns 200 when the service can accept traffic.

    There are no external dependencies yet, so this always succeeds.
    In Phase 4 it will also check the database connection.
    """
    return ReadyResponse(status="ready", service=settings.service_name)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    """Prometheus scrape endpoint, in Prometheus' plain-text format."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
