"""Entry point for the Payments Service.

Run locally (from services/payments):
    uvicorn app.main:app --port 8002 --reload
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.chaos import BackgroundFaults, ChaosConfig, log_active_faults, request_faults
from app.config import get_settings
from app.logging_config import setup_logging
from app.middleware import RequestMiddleware
from app.models import HealthResponse, ReadyResponse
from app.routes import router
from app.tracing import configure_tracing, instrument_app

settings = get_settings()

setup_logging(settings.log_level, settings.log_format, settings.service_name)
configure_tracing(settings)

# Chaos switches (docs/chaos.md). All off unless a CHAOS_* variable is set.
chaos_config = ChaosConfig(
    latency_ms=settings.chaos_latency_ms,
    error_rate=settings.chaos_error_rate,
    memory_leak_mb_per_min=settings.chaos_memory_leak_mb_per_min,
    cpu_burn=settings.chaos_cpu_burn,
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Start the background chaos faults (if any) with the app; stop them at shutdown."""
    log_active_faults(chaos_config)
    faults = BackgroundFaults(chaos_config)
    faults.start()
    yield
    faults.stop()


app = FastAPI(
    title="IncidentLens Payments Service",
    version=settings.service_version,
    lifespan=lifespan,
)
app.add_middleware(RequestMiddleware)
# Chaos request faults apply to the business routes only (not /health, /ready, /metrics).
app.include_router(router, dependencies=[Depends(request_faults(chaos_config))])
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
