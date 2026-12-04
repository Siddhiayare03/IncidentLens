"""Entry point for the Payments Service.

Run locally (from services/payments):
    uvicorn app.main:app --port 8002 --reload
"""

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.config import get_settings
from app.logging_config import setup_logging
from app.middleware import RequestMiddleware
from app.models import HealthResponse, ReadyResponse
from app.routes import router
from app.tracing import configure_tracing, instrument_app

settings = get_settings()

setup_logging(settings.log_level, settings.log_format, settings.service_name)
configure_tracing(settings)

app = FastAPI(
    title="IncidentLens Payments Service",
    version=settings.service_version,
)
app.add_middleware(RequestMiddleware)
app.include_router(router)
instrument_app(app)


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
