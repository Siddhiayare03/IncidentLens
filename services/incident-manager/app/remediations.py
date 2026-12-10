"""Remediation records (C4, Phase 6.2): proposal, human approval, execution report, audit log.

incident-manager does not change anything in the cluster. It keeps the record of who proposed
which fix, who approved it, and what happened; the remediator (services/remediator) does the
work. Lifecycle:

    proposed --approve--> approved --claim--> running --result--> succeeded | failed | refused | dry_run
       |                     |
       +--reject--> rejected  +--(not claimed in time)--> expired
       +--(nobody decided in time, or the incident ended)--> expired

Rules enforced here, whatever the callers do:
- ALLOWLIST: only these actions, only on these targets. Widening it is a code change, reviewed
  in a pull request: never a setting.
- Only an active incident (open or acknowledged) can get a proposal, an approval or a claim.
- At most one remediation in progress per incident, action and target (a database index).
- A claim succeeds once: the row is locked and moved out of "approved" in one transaction.
- Every step adds a row to remediation_audit (append-only, enforced by a database trigger) and
  an event to the incident's timeline.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db_models import ACTIVE_STATUSES, Incident, RcaReport, Remediation, RemediationAudit
from app.incidents import add_event, after_commit, commit, now, rollback
from app.metrics import REMEDIATIONS
from app.models import RemediationCreate, RemediationDecision, RemediationResult

# The only fixes that exist. Kept in step with the remediator's catalogue (services/remediator/
# app/actions.py); a test in each service checks its own copy.
ALLOWLIST: dict[str, frozenset[str]] = {
    "sync_app": frozenset({"orders", "payments", "inventory"}),
    "restart_deployment": frozenset({"orders", "payments", "inventory"}),
}
REMEDIATOR = "remediator"


class RemediationError(Exception):
    """The request breaks a rule. `status_code` is the HTTP answer."""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Ttl:
    proposal: timedelta
    approval: timedelta
    running: timedelta

    @classmethod
    def from_settings(cls, settings: Settings) -> "Ttl":
        return cls(proposal=timedelta(minutes=settings.remediation_proposal_ttl_minutes),
                   approval=timedelta(minutes=settings.remediation_approval_ttl_minutes),
                   running=timedelta(minutes=settings.remediation_running_timeout_minutes))


def _label(r: Remediation) -> str:
    return f"remediation #{r.id} ({r.action} {r.target})"


def _record(session: Session, r: Remediation, step: str, actor: str, message: str,
            details: dict | None = None, new_status: str | None = None) -> None:
    """One step: status change, audit row, timeline event, metric (after commit)."""
    at = now()
    if new_status is not None:
        r.status = new_status
        after_commit(session, lambda s=new_status: REMEDIATIONS.labels(s).inc())
    r.updated_at = at
    session.add(RemediationAudit(remediation_id=r.id, incident_id=r.incident_id, at=at, step=step,
                                 actor=actor, message=message, details=details or {}))
    add_event(r.incident, "remediation", f"{_label(r)}: {message}", actor, at)
    r.incident.updated_at = at


# ---------- expiry ----------

def expire_stale(session: Session, ttl: Ttl) -> int:
    """Close what nobody acted on in time. Called before every read and decision."""
    at = now()
    count = 0
    rows = session.scalars(select(Remediation).where(
        Remediation.status.in_(("proposed", "approved", "running"))).with_for_update()).all()
    for r in rows:
        why = None
        if r.status == "proposed" and r.incident.status not in ACTIVE_STATUSES:
            why = f"the incident is {r.incident.status}: nothing to fix any more"
        elif r.status == "proposed" and at - r.proposed_at > ttl.proposal:
            why = f"nobody decided within {_minutes(ttl.proposal)} minutes"
        elif r.status == "approved" and at - r.decided_at > ttl.approval:
            why = f"approved, but not started within {_minutes(ttl.approval)} minutes"
        if why:
            _record(session, r, "expired", "incident-manager", f"expired: {why}", new_status="expired")
            count += 1
        elif r.status == "running" and at - r.claimed_at > ttl.running:
            r.finished_at = at
            r.outcome_summary = (f"no result within {_minutes(ttl.running)} minutes: the remediator "
                                 "stopped while running it. Check the workload by hand.")
            _record(session, r, "failed", "incident-manager", r.outcome_summary, new_status="failed")
            count += 1
    if count:
        commit(session)
    else:
        rollback(session)   # release the row locks
    return count


def _minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


# ---------- reading ----------

def get(session: Session, remediation_id: int) -> Remediation:
    r = session.get(Remediation, remediation_id)
    if r is None:
        raise RemediationError(f"Remediation {remediation_id} not found", 404)
    return r


def audit_of(session: Session, r: Remediation) -> list[RemediationAudit]:
    return list(session.scalars(select(RemediationAudit)
                                .where(RemediationAudit.remediation_id == r.id)
                                .order_by(RemediationAudit.id)))


def list_remediations(session: Session, *, statuses: list[str] | None = None,
                      target: str | None = None, incident_id: uuid.UUID | None = None,
                      limit: int = 50) -> list[Remediation]:
    query = select(Remediation).order_by(Remediation.id.desc()).limit(limit)
    if statuses:
        query = query.where(Remediation.status.in_(statuses))
    if target:
        query = query.where(Remediation.target == target)
    if incident_id:
        query = query.where(Remediation.incident_id == incident_id)
    return list(session.scalars(query))


# ---------- the lifecycle ----------

def propose(session: Session, incident: Incident, data: RemediationCreate, proposer: str) -> Remediation:
    """A new proposal. proposer: 'remediator' (from an RCA) or 'person' (by hand)."""
    targets = ALLOWLIST.get(data.action, frozenset())
    if data.target not in targets:
        raise RemediationError(f"{data.action} is not allowed on '{data.target}' "
                               f"(allowed: {', '.join(sorted(targets))})", 422)
    if incident.status not in ACTIVE_STATUSES:
        raise RemediationError(f"The incident is {incident.status}: only open or acknowledged "
                               "incidents get remediations")
    if data.rca_id is not None:
        rca = session.get(RcaReport, data.rca_id)
        if rca is None or rca.incident_id != incident.id:
            raise RemediationError(f"RCA report {data.rca_id} does not belong to this incident", 422)
    at = now()
    source = "auto" if proposer == REMEDIATOR else "manual"
    actor = REMEDIATOR if proposer == REMEDIATOR else data.actor
    r = Remediation(incident=incident, action=data.action, target=data.target, status="proposed",
                    source=source, reason=data.reason, rca_id=data.rca_id, proposed_by=actor,
                    proposed_at=at, updated_at=at)
    session.add(r)
    try:
        session.flush()   # assigns r.id; the unique index refuses a second one in progress
    except IntegrityError as exc:
        rollback(session)
        raise RemediationError(f"{data.action} on '{data.target}' is already in progress for this "
                               "incident") from exc
    _record(session, r, "proposed", actor, f"proposed ({source}): {data.reason}",
            {"rca_id": data.rca_id, "source": source}, new_status="proposed")
    commit(session)
    return r


def _lock(session: Session, remediation_id: int) -> Remediation:
    r = session.scalars(select(Remediation).where(Remediation.id == remediation_id)
                        .with_for_update()).one_or_none()
    if r is None:
        rollback(session)
        raise RemediationError(f"Remediation {remediation_id} not found", 404)
    return r


def _refuse(session: Session, message: str) -> None:
    rollback(session)
    raise RemediationError(message)


def decide(session: Session, remediation_id: int, data: RemediationDecision, approve: bool) -> Remediation:
    """A person approves or rejects a proposal.

    Rejecting also works on an APPROVED remediation the remediator hasn't claimed yet: a person
    can withdraw an approval (the emergency stop, docs/remediation.md). Once claimed (running)
    it can't be stopped this way: the action is a single request that may already be sent.
    """
    r = _lock(session, remediation_id)
    allowed = ("proposed",) if approve else ("proposed", "approved")
    if r.status not in allowed:
        _refuse(session, f"{_label(r)} is {r.status}: only a proposed remediation can be approved"
                if approve else f"{_label(r)} is {r.status}: only a proposed or approved (not yet "
                                "started) remediation can be rejected")
    withdrawn = not approve and r.status == "approved"
    if approve and r.incident.status not in ACTIVE_STATUSES:
        _refuse(session, f"The incident is {r.incident.status}: nothing to fix any more")
    r.decided_by, r.decided_at, r.decision_comment = data.approver, now(), data.comment
    word = "approved" if approve else "rejected"
    action = "approval withdrawn" if withdrawn else word
    message = f"{action} by {data.approver}" + (f": {data.comment}" if data.comment else "")
    _record(session, r, word, data.approver, message, {"comment": data.comment}, new_status=word)
    commit(session)
    return r


def claim(session: Session, remediation_id: int, ttl: Ttl) -> Remediation:
    """The remediator takes an approved remediation. Succeeds once (the row is locked)."""
    r = _lock(session, remediation_id)
    if r.status != "approved":
        _refuse(session, f"{_label(r)} is {r.status}, not approved: not started")
    if now() - r.decided_at > ttl.approval:
        _record(session, r, "expired", "incident-manager",
                f"expired: approved, but not started within {_minutes(ttl.approval)} minutes",
                new_status="expired")
        commit(session)
        raise RemediationError(f"{_label(r)}: the approval expired; propose and approve it again")
    if r.incident.status not in ACTIVE_STATUSES:
        _record(session, r, "expired", "incident-manager",
                f"expired: the incident is {r.incident.status}", new_status="expired")
        commit(session)
        raise RemediationError(f"{_label(r)}: the incident is {r.incident.status}; not started")
    r.claimed_at = now()
    _record(session, r, "claimed", REMEDIATOR, "started by the remediator", new_status="running")
    commit(session)
    return r


def report_result(session: Session, remediation_id: int, data: RemediationResult) -> Remediation:
    """The remediator's report: what it checked, what it did, whether the service recovered."""
    r = _lock(session, remediation_id)
    if r.status != "running":
        _refuse(session, f"{_label(r)} is {r.status}, not running: result not accepted")
    r.finished_at = now()
    r.outcome_summary = data.summary
    r.outcome = data.details
    _record(session, r, data.outcome, REMEDIATOR, f"{data.outcome}: {data.summary}", data.details,
            new_status=data.outcome)
    commit(session)
    return r
