"""The incident itself: read from incident-manager, it sets the time window for everything else."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import httpx2 as httpx

from app.collectors.base import parse_time
from app.config import Settings
from app.evidence import EvidenceDraft, TimeWindow


class IncidentNotFound(Exception):
    """incident-manager has no incident with this ID."""


async def fetch_incident(http: httpx.AsyncClient, settings: Settings, incident_id: UUID) -> dict[str, Any]:
    """GET /incidents/{id}: the incident with its alerts and timeline."""
    response = await http.get(f"{settings.incident_manager_url}/incidents/{incident_id}")
    if response.status_code == 404:
        raise IncidentNotFound(str(incident_id))
    response.raise_for_status()
    return response.json()


def investigation_window(incident: dict[str, Any], settings: Settings, now: datetime) -> TimeWindow:
    """From `lookback_minutes` before the start, to 10 minutes after it resolved (or now).

    Capped at `max_window_hours`, counted from the start: the cause is near the beginning.
    """
    started = parse_time(incident["started_at"])
    resolved = parse_time(incident.get("resolved_at"))
    start = started - timedelta(minutes=settings.lookback_minutes)
    end = min(resolved + timedelta(minutes=10), now) if resolved else now
    end = min(end, start + timedelta(hours=settings.max_window_hours))
    if end <= start:  # a start time in the future (clock skew): look at the last lookback only
        end = now
        start = now - timedelta(minutes=settings.lookback_minutes)
    return TimeWindow(start=start, end=end)


def describe_incident(incident: dict[str, Any], settings: Settings) -> EvidenceDraft:
    """The incident as evidence: what fired, when, and how severe."""
    alerts = [
        {
            "alertname": alert["alertname"],
            "status": alert["status"],
            "category": alert.get("category"),
            "starts_at": alert["starts_at"],
            "ends_at": alert.get("ends_at"),
            "summary": alert.get("annotations", {}).get("summary"),
        }
        for alert in incident.get("alerts", [])
    ]
    names = ", ".join(f"{a['alertname']} ({a['status']})" for a in alerts) or "none (opened by hand)"
    return EvidenceDraft(
        source="incident",
        kind="incident.summary",
        title=f"Incident: {incident['title']}",
        summary=(
            f"{incident['service']} incident, {incident['severity']}, {incident['status']}, "
            f"started {incident['started_at']}. Alerts: {names}."
        ),
        signal="info",
        query=f"GET {settings.incident_manager_url}/incidents/{incident['id']}",
        data={
            "id": incident["id"],
            "service": incident["service"],
            "severity": incident["severity"],
            "status": incident["status"],
            "started_at": incident["started_at"],
            "resolved_at": incident.get("resolved_at"),
            "alerts": alerts,
        },
    )
