"""Entry point for the Incident Manager.

Run locally (from services/incident-manager, with PostgreSQL running; see docs/incident-manager.md):
    python -m app.migrate
    uvicorn app.main:app --port 8004 --reload
"""

import logging

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_settings
from app import incidents
from app.db import check_database, get_session
from app.logging_config import setup_logging
from app.middleware import RequestMiddleware
from app.metrics import INCIDENTS_ACTIVE
from app.models import HealthResponse, ReadyResponse
from app.remediation_routes import incident_router as remediation_incident_router
from app.remediation_routes import router as remediation_router
from app.routes import router
from app.webhook import router as webhook_router
from app.tracing import configure_tracing, instrument_app

settings = get_settings()

setup_logging(settings.log_level, settings.log_format, settings.service_name)
configure_tracing(settings)

logger = logging.getLogger(__name__)

app = FastAPI(
    title="IncidentLens Incident Manager",
    version=settings.service_version,
)
app.add_middleware(RequestMiddleware)
app.include_router(router)
app.include_router(webhook_router)
app.include_router(remediation_incident_router)
app.include_router(remediation_router)
instrument_app(app)


@app.exception_handler(OperationalError)
def database_unavailable(request: Request, exc: OperationalError) -> JSONResponse:
    """The database can't be reached (down, restarting, too many connections).

    Answer 503 Service Unavailable (try again later) instead of a generic 500,
    and log the cause. Still counted as a 5xx error in the availability SLO.
    """
    logger.error("Database unavailable during %s %s: %s", request.method, request.url.path,
                 exc.orig or exc)
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        content={"detail": "Database unavailable, try again later"})


@app.get("/health", response_model=HealthResponse, tags=["health"])
def health() -> HealthResponse:
    """Liveness check: returns 200 when the service process is up.

    It does NOT check the database: if PostgreSQL is down, restarting this
    service would not help, so Kubernetes must not kill it.
    """
    return HealthResponse(
        status="ok",
        service=settings.service_name,
        version=settings.service_version,
    )


@app.get("/ready", response_model=ReadyResponse, tags=["health"],
         responses={503: {"description": "The database is unreachable"}})
def ready(session: Session = Depends(get_session)) -> ReadyResponse:
    """Readiness check: 200 only when the database answers.

    While it fails, Kubernetes sends no traffic to this pod (but does not restart it).
    """
    try:
        check_database(session)
    except SQLAlchemyError as exc:
        logger.warning("Not ready: database check failed: %s", getattr(exc, "orig", None) or exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Database unreachable") from exc
    return ReadyResponse(status="ready", service=settings.service_name)


@app.get("/metrics", include_in_schema=False)
def metrics(session: Session = Depends(get_session)) -> Response:
    """Prometheus scrape endpoint, in Prometheus' plain-text format.

    incidents_active is read from the database at each scrape, so it is always right,
    even after a restart. If the database is down, the other metrics are still returned.
    """
    try:
        counts = incidents.active_counts(session)
        for severity in ("sev1", "sev2", "sev3", "sev4"):
            INCIDENTS_ACTIVE.labels(severity).set(counts.get(severity, 0))
    except SQLAlchemyError as exc:
        logger.warning("Could not count active incidents for /metrics: %s",
                       getattr(exc, "orig", None) or exc)
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
