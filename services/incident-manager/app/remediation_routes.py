"""HTTP endpoints for remediations (C4). The rules live in app/remediations.py.

Who may call what (app/auth.py):

    POST /incidents/{id}/remediations      remediator token (auto) or approval token (a person)
    GET  /incidents/{id}/remediations      anyone in the cluster (read-only, like incidents)
    GET  /remediations, /remediations/{id} anyone in the cluster
    POST /remediations/{id}/approve        approval token: a person
    POST /remediations/{id}/reject         approval token: a person
    POST /remediations/{id}/claim          remediator token
    POST /remediations/{id}/result         remediator token

Nothing here changes the cluster: the remediator does that, and only after an approval.
"""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app import remediations
from app.auth import Proposer, require_approval_token, require_proposer, require_remediator_token
from app.config import Settings, get_settings
from app.db import get_session
from app.models import (Remediation, RemediationCreate, RemediationDecision, RemediationDetail,
                        RemediationResult, RemediationStatus)
from app.routes import _get_or_404

logger = logging.getLogger(__name__)

incident_router = APIRouter(prefix="/incidents", tags=["remediations"])
router = APIRouter(prefix="/remediations", tags=["remediations"])

SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
AUTH_ERRORS = {401: {"description": "Missing or invalid token"},
               503: {"description": "Remediation is not configured (tokens not set)"}}


def _ttl(settings: Settings) -> remediations.Ttl:
    return remediations.Ttl.from_settings(settings)


def _http(exc: remediations.RemediationError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


def _detail(session: Session, r) -> RemediationDetail:
    return RemediationDetail.model_validate(
        {**Remediation.model_validate(r).model_dump(), "audit": remediations.audit_of(session, r)})


def _log(r, what: str) -> None:
    logger.info("Remediation #%s (%s %s, incident %s): %s", r.id, r.action, r.target,
                r.incident_id, what, extra={"incident_id": str(r.incident_id)})


@incident_router.post("/{incident_id}/remediations", response_model=RemediationDetail,
                      status_code=status.HTTP_201_CREATED,
                      responses={**AUTH_ERRORS, 404: {"description": "Incident not found"},
                                 409: {"description": "Incident not active, or already in progress"},
                                 422: {"description": "Action or target not on the allowlist"}})
def propose(incident_id: uuid.UUID, data: RemediationCreate, session: SessionDep,
            settings: SettingsDep, proposer: Annotated[Proposer, Depends(require_proposer)]):
    """Propose an allowlisted fix. It does nothing until a person approves it."""
    remediations.expire_stale(session, _ttl(settings))
    incident = _get_or_404(session, incident_id)
    try:
        r = remediations.propose(session, incident, data, proposer)
    except remediations.RemediationError as exc:
        logger.warning("Proposal refused for incident %s: %s", incident_id, exc)
        raise _http(exc) from exc
    _log(r, f"proposed by {r.proposed_by} ({r.source})")
    return _detail(session, r)


@incident_router.get("/{incident_id}/remediations", response_model=list[Remediation])
def list_for_incident(incident_id: uuid.UUID, session: SessionDep, settings: SettingsDep):
    remediations.expire_stale(session, _ttl(settings))
    _get_or_404(session, incident_id)
    return remediations.list_remediations(session, incident_id=incident_id, limit=200)


@router.get("", response_model=list[Remediation])
def list_all(session: SessionDep, settings: SettingsDep,
             status_filter: Annotated[list[RemediationStatus] | None, Query(alias="status")] = None,
             target: Annotated[str | None, Query(max_length=63)] = None,
             limit: Annotated[int, Query(ge=1, le=200)] = 50):
    """Newest first. ?status=approved is what the remediator asks for; repeat ?status= for several."""
    remediations.expire_stale(session, _ttl(settings))
    return remediations.list_remediations(session, statuses=status_filter, target=target, limit=limit)


@router.get("/{remediation_id}", response_model=RemediationDetail,
            responses={404: {"description": "Remediation not found"}})
def get_one(remediation_id: int, session: SessionDep, settings: SettingsDep):
    """One remediation with its whole audit trail."""
    remediations.expire_stale(session, _ttl(settings))
    try:
        return _detail(session, remediations.get(session, remediation_id))
    except remediations.RemediationError as exc:
        raise _http(exc) from exc


def _decide(remediation_id: int, data: RemediationDecision, session: Session, settings: Settings,
            approve: bool) -> RemediationDetail:
    remediations.expire_stale(session, _ttl(settings))
    try:
        r = remediations.decide(session, remediation_id, data, approve)
    except remediations.RemediationError as exc:
        logger.warning("Decision on remediation #%s refused: %s", remediation_id, exc)
        raise _http(exc) from exc
    _log(r, f"{r.status} by {r.decided_by}")
    return _detail(session, r)


@router.post("/{remediation_id}/approve", response_model=RemediationDetail,
             dependencies=[Depends(require_approval_token)],
             responses={**AUTH_ERRORS, 404: {"description": "Remediation not found"},
                        409: {"description": "Not proposed any more, or the incident ended"}})
def approve(remediation_id: int, data: RemediationDecision, session: SessionDep, settings: SettingsDep):
    """A person approves. The remediator must start within REMEDIATION_APPROVAL_TTL_MINUTES."""
    return _decide(remediation_id, data, session, settings, approve=True)


@router.post("/{remediation_id}/reject", response_model=RemediationDetail,
             dependencies=[Depends(require_approval_token)],
             responses={**AUTH_ERRORS, 404: {"description": "Remediation not found"},
                        409: {"description": "Not proposed any more"}})
def reject(remediation_id: int, data: RemediationDecision, session: SessionDep, settings: SettingsDep):
    return _decide(remediation_id, data, session, settings, approve=False)


@router.post("/{remediation_id}/claim", response_model=RemediationDetail,
             dependencies=[Depends(require_remediator_token)],
             responses={**AUTH_ERRORS, 404: {"description": "Remediation not found"},
                        409: {"description": "Not approved, approval expired, or already claimed"}})
def claim(remediation_id: int, session: SessionDep, settings: SettingsDep):
    """The remediator starts an approved remediation. Works once: a second claim gets 409."""
    try:
        r = remediations.claim(session, remediation_id, _ttl(settings))
    except remediations.RemediationError as exc:
        logger.warning("Claim of remediation #%s refused: %s", remediation_id, exc)
        raise _http(exc) from exc
    _log(r, "claimed by the remediator")
    return _detail(session, r)


@router.post("/{remediation_id}/result", response_model=RemediationDetail,
             dependencies=[Depends(require_remediator_token)],
             responses={**AUTH_ERRORS, 404: {"description": "Remediation not found"},
                        409: {"description": "Not running"}})
def result(remediation_id: int, data: RemediationResult, session: SessionDep):
    """The remediator's report: succeeded, failed, refused (a pre-check failed) or dry_run."""
    try:
        r = remediations.report_result(session, remediation_id, data)
    except remediations.RemediationError as exc:
        logger.warning("Result for remediation #%s refused: %s", remediation_id, exc)
        raise _http(exc) from exc
    _log(r, f"{r.status}: {r.outcome_summary}")
    return _detail(session, r)
