"""What every collector gets, and small helpers they share.

A collector is an async function `collect(ctx) -> list[EvidenceDraft]`. It only READS.
If its source can't be reached it raises; app/collect.py turns that into a CollectorError
in the bundle, so one broken source never hides the evidence from the others.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx2 as httpx

from app.config import Settings
from app.evidence import TimeWindow


@dataclass(frozen=True)
class CollectContext:
    """The incident being investigated and the clients to read evidence with."""

    incident: dict[str, Any]      # GET /incidents/{id} from incident-manager
    service: str                  # e.g. "orders" (the incident's service)
    namespace: str                # where the service runs
    window: TimeWindow            # the time range to look at
    incident_started: datetime    # splits the window into "before" and "during"
    settings: Settings
    http: httpx.AsyncClient       # Prometheus, Loki, Tempo, incident-manager
    kube: httpx.AsyncClient       # the Kubernetes API (read-only ServiceAccount)


# Services that depend on another one: their incidents also look at the dependency.
# (orders and incident-manager store their data in PostgreSQL.)
DEPENDENCIES: dict[str, list[str]] = {
    "orders": ["postgres"],
    "incident-manager": ["postgres"],
}

_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HEX = re.compile(r"\b(?:0x)?[0-9a-f]{12,}\b", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_SPACES = re.compile(r"\s+")


def message_template(text: str, max_length: int = 200) -> str:
    """Turn a message into a template, so the same error with different IDs groups together.

    "order 3f2a... not found after 512.3ms" -> "order <id> not found after <n>ms"
    """
    text = _UUID.sub("<id>", text)
    text = _HEX.sub("<id>", text)
    text = _NUMBER.sub("<n>", text)
    text = _SPACES.sub(" ", text).strip()
    return text[:max_length]


def parse_time(value: str | None) -> datetime | None:
    """Read an RFC 3339 time from an API (Kubernetes, incident-manager). None stays None."""
    if not value:
        return None
    # Python reads at most 6 decimals; Kubernetes and Prometheus may send 9.
    value = re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))
    return datetime.fromisoformat(value)


def format_value(value: float, unit: str) -> str:
    """Show a number the way a person reads it."""
    if unit == "ratio":
        return f"{value * 100:.1f} %"
    if unit == "seconds":
        return f"{value * 1000:.0f} ms" if value < 10 else f"{value:.1f} s"
    if unit == "bytes":
        return f"{value / 1024 / 1024:.0f} MiB"
    if unit == "req/s":
        return f"{value:.2f} req/s"
    if unit == "count":
        return f"{value:.0f}"
    return f"{value:g}"
