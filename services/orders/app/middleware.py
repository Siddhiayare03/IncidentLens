"""Request middleware: runs around every HTTP request.

For each request it:
1. records Prometheus metrics (request count and duration), and
2. writes one access-log line with method, route, path, status and duration.

/health, /ready and /metrics are skipped: Kubernetes and Prometheus call them every
few seconds, and counting or logging them would drown out real traffic.
"""

import logging
import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.metrics import LATENCY, REQUESTS

EXCLUDED_PATHS = {"/health", "/ready", "/metrics"}

access_logger = logging.getLogger("app.access")


def _log_level_for(status_code: int) -> int:
    """5xx = the service failed (ERROR); 4xx = the client sent a bad request (WARNING)."""
    if status_code >= 500:
        return logging.ERROR
    if status_code >= 400:
        return logging.WARNING
    return logging.INFO


class RequestMiddleware(BaseHTTPMiddleware):
    """Times, counts and logs every request that passes through the service."""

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
            duration = time.perf_counter() - start
            # FastAPI stores the matched route in the request scope.
            route = request.scope.get("route")
            route_label = route.path if route is not None else "unmatched"

            REQUESTS.labels(request.method, route_label, str(status_code)).inc()
            LATENCY.labels(request.method, route_label).observe(duration)

            duration_ms = round(duration * 1000, 2)
            access_logger.log(
                _log_level_for(status_code),
                "%s %s %d %.1fms",
                request.method,
                request.url.path,
                status_code,
                duration_ms,
                extra={
                    "method": request.method,
                    "route": route_label,
                    "path": request.url.path,
                    "status": status_code,
                    "duration_ms": duration_ms,
                },
            )
