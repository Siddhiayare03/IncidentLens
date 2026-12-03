"""Prometheus metrics for the Inventory Service.

Prometheus scrapes GET /metrics every 30 seconds and stores these numbers over time.

Request metrics (same in every IncidentLens service):
- http_requests_total{method, route, status}: counts every request.
  Used for request rate and error rate.
- http_request_duration_seconds{method, route}: request durations in buckets.
  Used for P95 / P99 latency.

The "route" label is the route *pattern* (e.g. /inventory/{item_id}), never the real
path, so each item ID does not create a new time series (high cardinality).
Probe and scrape endpoints are not counted, so they don't hide real traffic.
"""

import time

from prometheus_client import Counter, Gauge, Histogram
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

EXCLUDED_PATHS = {"/health", "/ready", "/metrics"}

REQUESTS = Counter(
    "http_requests",
    "Total HTTP requests handled.",
    ["method", "route", "status"],
)

LATENCY = Histogram(
    "http_request_duration_seconds",
    "Time taken to handle an HTTP request, in seconds.",
    ["method", "route"],
)

# ---------- Business metrics ----------
STOCK_LEVEL = Gauge(
    "inventory_stock_level",
    "Current stock quantity of each item.",
    ["item_id"],
)


class MetricsMiddleware(BaseHTTPMiddleware):
    """Times and counts every request that passes through the service."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.url.path in EXCLUDED_PATHS:
            return await call_next(request)

        start = time.perf_counter()
        # Assume failure; replaced by the real status if a response is produced.
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            # FastAPI stores the matched route in the request scope.
            route = request.scope.get("route")
            route_label = route.path if route is not None else "unmatched"
            REQUESTS.labels(request.method, route_label, str(status_code)).inc()
            LATENCY.labels(request.method, route_label).observe(time.perf_counter() - start)
