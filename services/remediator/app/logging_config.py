"""Logging setup: JSON lines for machines (Loki), or plain text for people.

LOG_FORMAT=json  (used in Kubernetes) writes one JSON object per line, e.g.
  {"timestamp": "2026-12-04T10:15:02.123Z", "level": "INFO", "service": "orders",
   "logger": "app.access", "message": "GET /orders 200 3.1ms", "method": "GET", ...}
LOG_FORMAT=text  (default, for running uvicorn on your PC) writes readable lines.

Anything passed with logger.info(..., extra={"key": value}) becomes an extra JSON field.
Lines written while a request is being traced also get "trace_id" and "span_id",
which link the log line to its trace in Tempo.
"""

import json
import logging
import sys
from datetime import datetime, timezone

from opentelemetry import trace

# Attributes every LogRecord has. Anything else on a record came from `extra=`.
# color_message: uvicorn's copy of the message with terminal colour codes; useless in Loki.
_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "color_message"}

TEXT_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


class JsonFormatter(logging.Formatter):
    """Formats each log record as a single line of JSON."""

    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, tz=timezone.utc)
        entry = {
            "timestamp": timestamp.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # The span active right now (if any): the same IDs Tempo stores for the trace.
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid:
            entry["trace_id"] = format(span_context.trace_id, "032x")
            entry["span_id"] = format(span_context.span_id, "016x")
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        # default=str: anything JSON can't encode (e.g. Decimal) is written as text.
        return json.dumps(entry, default=str)


def setup_logging(level: str, log_format: str, service: str) -> None:
    """Send all logs (ours and uvicorn's) to stdout in the chosen format.

    Containers should log to stdout: Kubernetes stores it, and Alloy ships it to Loki.
    """
    handler = logging.StreamHandler(sys.stdout)
    if log_format == "json":
        handler.setFormatter(JsonFormatter(service))
    else:
        handler.setFormatter(logging.Formatter(TEXT_FORMAT))

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # uvicorn sets up its own handlers; route its messages through ours instead.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True

    # Our request middleware writes one access line per request (and skips probes),
    # so uvicorn's own access log would only duplicate it.
    logging.getLogger("uvicorn.access").disabled = True

    # The HTTP client logs every request at INFO: one investigation makes ~20 of them.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
