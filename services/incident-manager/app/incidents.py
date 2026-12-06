"""Incident business rules: creating incidents, the status lifecycle and the timeline.

The routes (app/routes.py) handle HTTP; this module holds the rules, so they can be
tested and reused (the Alertmanager webhook in Milestone 4.3 will call the same functions).

Status lifecycle:

    open --> acknowledged --> resolved --> closed
      |                          ^  |
      +--------------------------+  +--> open   (reopen: the problem came back)

Every change also adds an event to the incident's timeline, so its history is never lost.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db_models import Incident, IncidentEvent
from app.models import IncidentCreate, IncidentUpdate, NoteCreate

# For each status: the statuses it may change to.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"acknowledged", "resolved"}),
    "acknowledged": frozenset({"resolved"}),
    "resolved": frozenset({"closed", "open"}),
    "closed": frozenset(),  # final: open a new incident instead
}


class InvalidTransition(Exception):
    """The requested status change is not allowed by the lifecycle."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _add_event(incident: Incident, kind: str, message: str, actor: str, at: datetime) -> None:
    incident.events.append(IncidentEvent(at=at, kind=kind, message=message, actor=actor))


def create_incident(session: Session, data: IncidentCreate) -> Incident:
    now = _now()
    incident = Incident(
        id=uuid.uuid4(),
        title=data.title,
        service=data.service,
        summary=data.summary,
        severity=data.severity,
        status="open",
        started_at=data.started_at or now,
        created_at=now,
        updated_at=now,
    )
    _add_event(incident, "created", f"Incident opened with severity {data.severity}", data.actor, now)
    session.add(incident)
    session.commit()
    return incident


def get_incident(session: Session, incident_id: uuid.UUID) -> Incident | None:
    return session.get(Incident, incident_id)


def list_incidents(
    session: Session,
    *,
    status: str | None = None,
    service: str | None = None,
    severity: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[Incident], int]:
    """Newest first. Returns one page and the total number of matches."""
    query = select(Incident)
    if status is not None:
        query = query.where(Incident.status == status)
    if service is not None:
        query = query.where(Incident.service == service)
    if severity is not None:
        query = query.where(Incident.severity == severity)

    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = session.scalars(
        query.order_by(Incident.created_at.desc(), Incident.id).limit(limit).offset(offset)
    ).all()
    return list(page), total


def _change_status(incident: Incident, new_status: str, actor: str, now: datetime) -> None:
    old_status = incident.status
    if new_status not in ALLOWED_TRANSITIONS[old_status]:
        allowed = ", ".join(sorted(ALLOWED_TRANSITIONS[old_status])) or "none (closed is final)"
        raise InvalidTransition(
            f"Cannot change status from '{old_status}' to '{new_status}'. Allowed: {allowed}"
        )

    incident.status = new_status
    if new_status == "acknowledged":
        incident.acknowledged_at = now
    elif new_status == "resolved":
        incident.resolved_at = now
    elif new_status == "closed":
        incident.closed_at = now
    elif new_status == "open":  # reopened: it is no longer resolved
        incident.resolved_at = None

    message = f"Status changed from {old_status} to {new_status}"
    if old_status == "resolved" and new_status == "open":
        message = "Incident reopened (was resolved)"
    _add_event(incident, "status_changed", message, actor, now)


def update_incident(session: Session, incident: Incident, data: IncidentUpdate) -> Incident:
    """Apply a status and/or severity change. Raises InvalidTransition (nothing is saved)."""
    now = _now()
    changed = False
    try:
        if data.status is not None:
            _change_status(incident, data.status, data.actor, now)
            changed = True
        if data.severity is not None and data.severity != incident.severity:
            _add_event(incident, "severity_changed",
                       f"Severity changed from {incident.severity} to {data.severity}",
                       data.actor, now)
            incident.severity = data.severity
            changed = True
    except InvalidTransition:
        session.rollback()  # undo any half-applied change in this session
        raise

    if changed:
        incident.updated_at = now
        session.commit()
    return incident


def add_note(session: Session, incident: Incident, data: NoteCreate) -> IncidentEvent:
    now = _now()
    _add_event(incident, "note", data.message, data.actor, now)
    incident.updated_at = now
    session.commit()
    return incident.events[-1]
