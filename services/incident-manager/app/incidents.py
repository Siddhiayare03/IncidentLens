"""Incident business rules: creating incidents, the status lifecycle and the timeline.

The routes (app/routes.py) handle HTTP; this module holds the rules, so they can be
tested and reused. The Alertmanager webhook (app/alert_ingest.py) uses the same functions.

Status lifecycle:

    open --> acknowledged --> resolved --> closed
      |                          ^  |
      +--------------------------+  +--> open   (reopen: the problem came back)

Every change also adds an event to the incident's timeline, so its history is never lost.

Metrics are recorded only after the database commit succeeds (see commit()), so a change
that is rolled back is never counted.
"""

import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import StatsExclusion
from app.db_models import Incident, IncidentEvent, RcaReport
from app.metrics import INCIDENT_STATUS_CHANGES, INCIDENT_TIME_TO_RESOLVE, INCIDENTS_CREATED, RCA_REPORTS
from app.models import IncidentCreate, IncidentUpdate, NoteCreate, RcaCreate

# For each status: the statuses it may change to.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"acknowledged", "resolved"}),
    "acknowledged": frozenset({"resolved"}),
    "resolved": frozenset({"closed", "open"}),
    "closed": frozenset(),  # final: open a new incident instead
}


class InvalidTransition(Exception):
    """The requested status change is not allowed by the lifecycle."""


class InvalidChange(Exception):
    """The requested change is not valid for this incident (e.g. a start time after detection)."""


def now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- Transactions: metrics only after a successful commit ----------

def after_commit(session: Session, action: Callable[[], None]) -> None:
    """Run `action` (e.g. a metric increment) once the current transaction is committed."""
    session.info.setdefault("after_commit", []).append(action)


def commit(session: Session) -> None:
    session.commit()
    for action in session.info.pop("after_commit", []):
        action()


def rollback(session: Session) -> None:
    session.rollback()
    session.info.pop("after_commit", None)


# ---------- Building blocks ----------

def add_event(incident: Incident, kind: str, message: str, actor: str, at: datetime) -> None:
    incident.events.append(IncidentEvent(at=at, kind=kind, message=message, actor=actor))


def new_incident(session: Session, *, title: str, service: str, severity: str,
                 summary: str | None, started_at: datetime | None, actor: str, source: str = "manual",
                 dedup_key: str | None = None, detected_at: datetime | None = None,
                 reason: str | None = None) -> Incident:
    """Add a new open incident to the session (not committed yet).

    started_at None means "now": the same instant as created_at (one clock reading).
    """
    at = now()
    incident = Incident(
        id=uuid.uuid4(), title=title, service=service, summary=summary, severity=severity,
        status="open", source=source, dedup_key=dedup_key, started_at=started_at or at,
        detected_at=detected_at, created_at=at, updated_at=at,
    )
    message = f"Incident opened with severity {severity}"
    if reason:
        message += f" ({reason})"
    add_event(incident, "created", message, actor, at)
    session.add(incident)
    after_commit(session, lambda: INCIDENTS_CREATED.labels(severity).inc())
    return incident


def change_status(session: Session, incident: Incident, new_status: str, actor: str,
                  at: datetime, *, message: str | None = None,
                  resolved_at: datetime | None = None) -> None:
    """Move the incident to new_status if the lifecycle allows it (raises InvalidTransition)."""
    old_status = incident.status
    if new_status not in ALLOWED_TRANSITIONS[old_status]:
        allowed = ", ".join(sorted(ALLOWED_TRANSITIONS[old_status])) or "none (closed is final)"
        raise InvalidTransition(
            f"Cannot change status from '{old_status}' to '{new_status}'. Allowed: {allowed}"
        )

    incident.status = new_status
    if new_status == "acknowledged":
        incident.acknowledged_at = at
    elif new_status == "resolved":
        # Alerts know when the problem really ended, which can be before this notification.
        incident.resolved_at = resolved_at or at
        seconds = max((incident.resolved_at - incident.started_at).total_seconds(), 0)
        severity = incident.severity
        after_commit(session, lambda: INCIDENT_TIME_TO_RESOLVE.labels(severity).observe(seconds))
    elif new_status == "closed":
        incident.closed_at = at
    elif new_status == "open":  # reopened: it is no longer resolved
        incident.resolved_at = None

    if message is None:
        message = f"Status changed from {old_status} to {new_status}"
        if old_status == "resolved" and new_status == "open":
            message = "Incident reopened (was resolved)"
    add_event(incident, "status_changed", message, actor, at)
    incident.updated_at = at
    after_commit(session, lambda: INCIDENT_STATUS_CHANGES.labels(new_status).inc())


def change_severity(incident: Incident, new_severity: str, actor: str, at: datetime,
                    reason: str | None = None) -> None:
    message = f"Severity changed from {incident.severity} to {new_severity}"
    if reason:
        message += f" ({reason})"
    add_event(incident, "severity_changed", message, actor, at)
    incident.severity = new_severity
    incident.updated_at = at


# ---------- API operations ----------

def create_incident(session: Session, data: IncidentCreate) -> Incident:
    incident = new_incident(
        session, title=data.title, service=data.service, severity=data.severity,
        summary=data.summary, started_at=data.started_at, actor=data.actor,
    )
    commit(session)
    return incident


def get_incident(session: Session, incident_id: uuid.UUID) -> Incident | None:
    return session.get(Incident, incident_id)


def list_incidents(
    session: Session,
    *,
    status: str | None = None,
    service: str | None = None,
    severity: str | None = None,
    source: str | None = None,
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
    if source is not None:
        query = query.where(Incident.source == source)

    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = session.scalars(
        query.order_by(Incident.created_at.desc(), Incident.id).limit(limit).offset(offset)
    ).all()
    return list(page), total


def update_incident(session: Session, incident: Incident, data: IncidentUpdate) -> Incident:
    """Apply status, severity and/or start-time changes.

    Raises InvalidTransition or InvalidChange; then nothing is saved.
    """
    at = now()
    changed = False
    try:
        if data.started_at is not None and data.started_at != incident.started_at:
            limit = incident.detected_at or incident.created_at
            if data.started_at > limit:
                raise InvalidChange(
                    f"started_at cannot be later than when the incident was "
                    f"{'detected' if incident.detected_at else 'recorded'} ({limit.isoformat()})"
                )
            add_event(incident, "start_time_changed",
                      f"Start time corrected from {incident.started_at.isoformat()} "
                      f"to {data.started_at.isoformat()}", data.actor, at)
            incident.started_at = data.started_at
            changed = True
        if data.status is not None:
            change_status(session, incident, data.status, data.actor, at)
            changed = True
        if data.severity is not None and data.severity != incident.severity:
            change_severity(incident, data.severity, data.actor, at)
            changed = True
    except (InvalidTransition, InvalidChange):
        rollback(session)  # undo any half-applied change in this session
        raise

    if changed:
        incident.updated_at = at
        commit(session)
    return incident


def add_note(session: Session, incident: Incident, data: NoteCreate) -> IncidentEvent:
    at = now()
    add_event(incident, "note", data.message, data.actor, at)
    incident.updated_at = at
    commit(session)
    return incident.events[-1]


# ---------- RCA reports (Milestone 5.2) ----------

RCA_ACTOR = "investigator"


def add_rca(session: Session, incident: Incident, data: RcaCreate) -> RcaReport:
    """Store an RCA report and note it in the timeline. The incident's status doesn't change:
    a report is advice for the people handling the incident, not an action."""
    at = now()
    rca = RcaReport(created_at=at, method=data.method, conclusion=data.conclusion,
                    root_cause=data.root_cause, title=data.title, confidence=data.confidence,
                    summary=data.summary, report=data.report)
    incident.rca_reports.append(rca)
    message = f"RCA ({data.method}): inconclusive"
    if data.conclusion == "root_cause":
        message = f"RCA ({data.method}): probable root cause {data.root_cause}"
        if data.confidence is not None:
            message += f" ({data.confidence:.0%} confidence)"
    add_event(incident, "rca_attached", message, RCA_ACTOR, at)
    incident.updated_at = at
    after_commit(session, lambda: RCA_REPORTS.labels(data.conclusion).inc())
    commit(session)
    return rca


def latest_rca(incident: Incident) -> RcaReport | None:
    return incident.rca_reports[-1] if incident.rca_reports else None


# ---------- Reliability statistics ----------

def _duration_stats(session: Session, since: datetime, start, end, skip: set[uuid.UUID]) -> dict:
    """Count, mean, median, 90th percentile and max of (end - start) in seconds.

    Over incidents created since `since`, leaving out the IDs in `skip`. The median and p90
    are not pulled by one extreme incident the way the mean is.
    """
    seconds = func.extract("epoch", end - start)
    query = (select(func.count(seconds), func.avg(seconds),
                    func.percentile_cont(0.5).within_group(seconds),
                    func.percentile_cont(0.9).within_group(seconds), func.max(seconds))
             .where(Incident.created_at >= since, start.is_not(None), end.is_not(None)))
    if skip:
        query = query.where(Incident.id.not_in(skip))
    count, mean, median, p90, worst = session.execute(query).one()

    def rounded(value):
        return round(float(value), 1) if value is not None else None

    return {"count": count, "mean_seconds": rounded(mean), "median_seconds": rounded(median),
            "p90_seconds": rounded(p90), "max_seconds": rounded(worst)}


def incident_stats(session: Session, days: int,
                   exclusions: dict[uuid.UUID, StatsExclusion] | None = None,
                   include_excluded: bool = False) -> dict:
    """Counts and MTTD / MTTA / MTTR, minus the configured exclusions (unless include_excluded).

    scope "all" leaves an incident out of everything; scope "timing" only out of the durations.
    """
    since = now() - timedelta(days=days)
    exclusions = {} if include_excluded else (exclusions or {})
    skip_all = {iid for iid, rule in exclusions.items() if rule.scope == "all"}
    skip_timing = set(exclusions)

    def counts(column) -> dict[str, int]:
        query = select(column, func.count()).where(Incident.created_at >= since).group_by(column)
        if skip_all:
            query = query.where(Incident.id.not_in(skip_all))
        return {value: n for value, n in session.execute(query).all()}

    # Only the exclusions that matter for this window are listed.
    in_window = session.execute(
        select(Incident.id, Incident.title)
        .where(Incident.created_at >= since, Incident.id.in_(skip_timing))
    ).all() if skip_timing else []
    excluded = [{"id": iid, "title": title, "scope": exclusions[iid].scope,
                 "reason": exclusions[iid].reason} for iid, title in in_window]

    by_status = counts(Incident.status)
    return {
        "days": days,
        "since": since,
        "total": sum(by_status.values()),
        "by_status": by_status,
        "by_severity": counts(Incident.severity),
        "by_source": counts(Incident.source),
        # MTTD: problem began -> monitoring noticed (alert-opened incidents only).
        "mttd": _duration_stats(session, since, Incident.started_at, Incident.detected_at, skip_timing),
        # MTTA: monitoring noticed (or incident recorded) -> a human acknowledged.
        "mtta": _duration_stats(session, since,
                                func.coalesce(Incident.detected_at, Incident.created_at),
                                Incident.acknowledged_at, skip_timing),
        # MTTR: problem began -> users no longer affected.
        "mttr": _duration_stats(session, since, Incident.started_at, Incident.resolved_at, skip_timing),
        "include_excluded": include_excluded,
        "excluded": sorted(excluded, key=lambda e: str(e["id"])),
    }


def active_counts(session: Session) -> dict[str, int]:
    """Open or acknowledged incidents, by severity (for the incidents_active gauge)."""
    rows = session.execute(
        select(Incident.severity, func.count())
        .where(Incident.status.in_(("open", "acknowledged")))
        .group_by(Incident.severity)
    ).all()
    return {severity: n for severity, n in rows}
