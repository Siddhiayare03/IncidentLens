"""Entry point for the Orders Service.

Run locally (from services/orders, with PostgreSQL running; see docs/database.md):
    python -m app.migrate
    uvicorn app.main:app --port 8001 --reload
"""

import logging

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.config import get_settings
from app.logging_config import setup_logging
from app.middleware import RequestMiddleware
from app.models import HealthResponse, ReadyResponse
from app.routes import router
from app.tracing import configure_tracing, instrument_app

settings = get_settings()

setup_logging(settings.log_level, settings.log_format, settings.service_name)
configure_tracing(settings)

logger = logging.getLogger(__name__)

app = FastAPI(
    title="IncidentLens Orders Service",
    version=settings.service_version,
)
app.add_middleware(RequestMiddleware)
app.include_router(router)
instrument_app(app)


@app.exception_handler(OperationalError)
@app.exception_handler(PoolTimeoutError)
def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
    """The database can't be used: down, restarting, refusing connections, or every
    pooled connection is busy (PoolTimeoutError, e.g. connection exhaustion).

    Answer 503 Service Unavailable (try again later) instead of a generic 500, and log the
    cause. It still counts as a 5xx in the availability SLO, which is the point: users
    are affected, so the error budget and the error-rate alerts must see it.
    """
    logger.error("Database unavailable during %s %s: %s", request.method, request.url.path,
                 getattr(exc, "orig", None) or exc)
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        content={"detail": "Database unavailable, try again later"})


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

    Deliberately does NOT check the database (Milestone 4.5 decision). If the database
    fails, orders keeps receiving requests and answers 503, which the error-rate and SLO
    alerts count. If this check failed instead, Kubernetes would stop sending traffic to
    the pod: clients would get "connection refused", which the service's own metrics
    never see (the blind spot in docs/slo.md). The migrations init container already
    waits for the database before the app starts.
    """
    return ReadyResponse(status="ready", service=settings.service_name)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    """Prometheus scrape endpoint, in Prometheus' plain-text format."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
