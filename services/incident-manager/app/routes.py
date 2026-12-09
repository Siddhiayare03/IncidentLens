"""HTTP endpoints for incidents. The rules themselves live in app/incidents.py."""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from opentelemetry import trace
from sqlalchemy.orm import Session

from app import incidents, postmortem
from app.auth import require_rca_token
from app.config import Settings, get_settings
from app.db import get_session
from app.db_models import Incident as IncidentRow
from app.models import (
    Event,
    IncidentCreate,
    IncidentDetail,
    IncidentPage,
    IncidentStats,
    IncidentUpdate,
    NoteCreate,
    RcaCreate,
    RcaReport,
    Severity,
    Source,
    Status,
)

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

router = APIRouter(prefix="/incidents", tags=["incidents"])

SessionDep = Annotated[Session, Depends(get_session)]


def _get_or_404(session: Session, incident_id: uuid.UUID) -> IncidentRow:
    incident = incidents.get_incident(session, incident_id)
    if incident is None:
        logger.warning("Incident %s not found", incident_id)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Incident '{incident_id}' not found")
    return incident


@router.post("", response_model=IncidentDetail, status_code=status.HTTP_201_CREATED)
def create_incident(data: IncidentCreate, session: SessionDep) -> IncidentRow:
    with tracer.start_as_current_span("incidents.create") as span:
        span.set_attribute("incident.service", data.service)
        span.set_attribute("incident.severity", data.severity)
        incident = incidents.create_incident(session, data)
        span.set_attribute("incident.id", str(incident.id))
    logger.info("Opened incident %s (%s, %s): %s", incident.id, data.service, data.severity,
                data.title, extra={"incident_id": str(incident.id)})
    return incident


@router.get("", response_model=IncidentPage)
def list_incidents(
    session: SessionDep,
    status_filter: Annotated[Status | None, Query(alias="status")] = None,
    service: Annotated[str | None, Query(max_length=63)] = None,
    severity: Severity | None = None,
    source: Source | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> IncidentPage:
    items, total = incidents.list_incidents(
        session, status=status_filter, service=service, severity=severity, source=source,
        limit=limit, offset=offset,
    )
    return IncidentPage(items=items, total=total, limit=limit, offset=offset)


# Declared before /{incident_id}, so "stats" is never mistaken for an incident id.
@router.get("/stats", response_model=IncidentStats)
def incident_stats(
    session: SessionDep,
    settings: Annotated[Settings, Depends(get_settings)],
    days: Annotated[int, Query(ge=1, le=365, description="Look back this many days")] = 7,
    include_excluded: Annotated[bool, Query(
        description="Raw numbers: ignore the configured exclusions (STATS_EXCLUSIONS)")] = False,
) -> dict:
    """Counts and MTTD / MTTA / MTTR (mean, median, p90, max) over the last `days` days.

    Incidents listed in STATS_EXCLUSIONS (tests, broken timestamps) are left out and listed
    under `excluded` with their reason; the incidents themselves are not changed.
    """
    return incidents.incident_stats(session, days, settings.stats_exclusions, include_excluded)


@router.get("/{incident_id}", response_model=IncidentDetail)
def get_incident(incident_id: uuid.UUID, session: SessionDep) -> IncidentRow:
    return _get_or_404(session, incident_id)


@router.patch("/{incident_id}", response_model=IncidentDetail)
def update_incident(incident_id: uuid.UUID, data: IncidentUpdate, session: SessionDep) -> IncidentRow:
    incident = _get_or_404(session, incident_id)
    old_status = incident.status
    try:
        incidents.update_incident(session, incident, data)
    except incidents.InvalidTransition as exc:
        logger.warning("Incident %s: %s", incident_id, exc)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except incidents.InvalidChange as exc:
        logger.warning("Incident %s: %s", incident_id, exc)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    if incident.status != old_status:
        logger.info("Incident %s: %s -> %s by %s", incident_id, old_status, incident.status,
                    data.actor, extra={"incident_id": str(incident_id)})
    return incident


@router.post("/{incident_id}/notes", response_model=Event, status_code=status.HTTP_201_CREATED)
def add_note(incident_id: uuid.UUID, data: NoteCreate, session: SessionDep):
    incident = _get_or_404(session, incident_id)
    return incidents.add_note(session, incident, data)


@router.get("/{incident_id}/postmortem", response_class=Response,
            responses={200: {"content": {"text/markdown": {}},
                             "description": "The postmortem draft, as Markdown"},
                       404: {"description": "Incident not found"}})
def postmortem_draft(
    incident_id: uuid.UUID,
    session: SessionDep,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """A postmortem draft for this incident, pre-filled from its record (read-only).

    Same sections as docs/postmortems/TEMPLATE.md; the parts that need human judgement are TODO.
    """
    incident = _get_or_404(session, incident_id)
    with tracer.start_as_current_span("incidents.postmortem") as span:
        span.set_attribute("incident.id", str(incident_id))
        markdown = postmortem.render(incident, runbook_base_url=settings.runbook_base_url,
                                     generated_at=incidents.now(),
                                     rca=incidents.latest_rca(incident))
    return Response(content=markdown, media_type="text/markdown; charset=utf-8")


@router.post("/{incident_id}/rca", response_model=RcaReport, status_code=status.HTTP_201_CREATED,
             dependencies=[Depends(require_rca_token)],
             responses={401: {"description": "Missing or invalid token"},
                        404: {"description": "Incident not found"}})
def add_rca(incident_id: uuid.UUID, data: RcaCreate, session: SessionDep):
    """Store a root cause analysis report (sent by the investigator, with RCA_TOKEN).

    Adds an `rca_attached` event to the timeline; the incident's status doesn't change.
    """
    incident = _get_or_404(session, incident_id)
    rca = incidents.add_rca(session, incident, data)
    logger.info("Incident %s: RCA %s (%s, %s)", incident_id, data.conclusion,
                data.root_cause or "-", data.method, extra={"incident_id": str(incident_id)})
    return rca


@router.get("/{incident_id}/rca", response_model=RcaReport,
            responses={404: {"description": "Incident not found, or not investigated yet"}})
def get_rca(incident_id: uuid.UUID, session: SessionDep):
    """The newest RCA report for this incident (older ones stay in the database)."""
    incident = _get_or_404(session, incident_id)
    rca = incidents.latest_rca(incident)
    if rca is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Incident '{incident_id}' has no RCA report yet")
    return rca
