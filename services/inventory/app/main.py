"""Entry point for the Inventory Service.

Run locally (from services/inventory):
    uvicorn app.main:app --port 8003 --reload
"""

import logging

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.config import get_settings
from app.metrics import STOCK_LEVEL, MetricsMiddleware
from app.models import HealthResponse, ReadyResponse
from app.routes import router
from app.storage import get_store

settings = get_settings()

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)

app = FastAPI(
    title="IncidentLens Inventory Service",
    version=settings.service_version,
)
app.add_middleware(MetricsMiddleware)
app.include_router(router)

# Publish the starting stock levels so they appear in Prometheus before any update.
for _item in get_store().list_all():
    STOCK_LEVEL.labels(_item.item_id).set(_item.quantity)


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
