"""Turn Alertmanager notifications into incidents (Milestone 4.3).

For each FIRING alert:
  1. Already seen (same fingerprint and start time)?    -> duplicate: only note we saw it again.
  2. An active incident for the same service?             -> attach the alert to it (correlation),
     unless all its firing alerts are STALE (see below): then it is resolved first.
  3. That service's incident resolved within the reopen window?  -> reopen it (flapping).
  4. Otherwise                                            -> open a new incident.
  The alert is classified (app/classification.py); if it is worse than the incident's
  severity, the severity is raised.

For each RESOLVED alert:
  - mark it resolved; when ALL alerts of an incident are resolved, the incident is
    auto-resolved, with resolved_at = when the last alert cleared. Closing stays human.

Alertmanager re-sends notifications (repeat_interval) and retries failures, so processing
is idempotent: the same notification twice changes nothing.

Stale alerts: Alertmanager re-sends a firing alert every repeat_interval (1 hour for this
webhook). An alert not heard from for much longer (STALE_ALERT_HOURS, default 3) lost its
"resolved" notification, e.g. because the cluster was shut down while it fired (Alertmanager
doesn't keep that state). Found in the 4.6 chaos drills: such an incident stayed open for a
day and swallowed an unrelated new alert. When a new alert arrives for the service, stale
alerts are marked resolved (at their last notification) and the incident is auto-resolved
if nothing else is firing, so the new alert gets an incident of its own.

Two webhooks for the same service can arrive at the same moment. The database allows only
one active incident per service (unique index on dedup_key), so the second insert fails;
the whole notification is then processed again and attaches to the incident just created.
"""

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import incidents
from app.classification import classify, worse
from app.config import Settings
from app.db_models import ACTIVE_STATUSES, Incident, IncidentAlert
from app.metrics import WEBHOOK_ALERTS
from app.models import AlertmanagerAlert, AlertmanagerWebhook, WebhookResult

ACTOR = "alertmanager"
MAX_ATTEMPTS = 3

logger = logging.getLogger(__name__)


def _service_of(alert: AlertmanagerAlert) -> str:
    return (alert.labels.get("service") or "unknown")[:63]


def _title(service: str, summary: str) -> str:
    """Our alert summaries usually start with the service name already: don't repeat it."""
    title = summary if summary.startswith(service) else f"{service}: {summary}"
    return title[:200]


def _find_alert(session: Session, alert: AlertmanagerAlert) -> IncidentAlert | None:
    return session.scalar(
        select(IncidentAlert).where(IncidentAlert.fingerprint == alert.fingerprint,
                                    IncidentAlert.starts_at == alert.starts_at)
    )


def _active_incident(session: Session, service: str) -> Incident | None:
    # FOR UPDATE: lock the row, so two webhooks don't change the same incident at once.
    return session.scalar(
        select(Incident)
        .where(Incident.dedup_key == service, Incident.status.in_(ACTIVE_STATUSES))
        .with_for_update()
    )


def _recently_resolved(session: Session, service: str, since: datetime) -> Incident | None:
    return session.scalar(
        select(Incident)
        .where(Incident.dedup_key == service, Incident.status == "resolved",
               Incident.resolved_at >= since)
        .order_by(Incident.resolved_at.desc())
        .limit(1)
        .with_for_update()
    )


def _expire_stale_alerts(session: Session, incident: Incident, settings: Settings, at: datetime) -> None:
    """Resolve the incident's firing alerts that Alertmanager stopped re-sending long ago."""
    limit = at - timedelta(hours=settings.stale_alert_hours)
    stale = [a for a in incident.alerts if a.status == "firing" and a.last_seen_at < limit]
    for old in stale:
        old.status = "resolved"
        old.ends_at = old.last_seen_at
        hours = round((at - old.last_seen_at).total_seconds() / 3600, 1)
        incidents.add_event(
            incident, "alert_resolved",
            f"{old.alertname} presumed resolved: no notification from Alertmanager for {hours} h "
            f"(firing alerts are re-sent every hour; its resolve was probably lost)",
            ACTOR, at,
        )
    if stale and all(a.status == "resolved" for a in incident.alerts):
        incidents.change_status(session, incident, "resolved", ACTOR, at,
                                message="Auto-resolved: its alerts went stale",
                                resolved_at=max(a.ends_at for a in incident.alerts))


def _firing(session: Session, alert: AlertmanagerAlert, settings: Settings,
            at: datetime) -> WebhookResult:
    alertname = alert.labels["alertname"]
    existing = _find_alert(session, alert)
    if existing is not None:
        existing.last_seen_at = at
        return WebhookResult(fingerprint=alert.fingerprint, alertname=alertname,
                             action="duplicate", incident_id=existing.incident_id)

    service = _service_of(alert)
    result = classify(alertname, alert.labels.get("severity"), service, settings.service_tiers)
    summary = alert.annotations.get("summary") or alertname

    incident = _active_incident(session, service)
    if incident is not None:
        _expire_stale_alerts(session, incident, settings, at)
        if incident.status not in ACTIVE_STATUSES:
            incident = None
            session.flush()  # free the "one active incident per service" slot first
    action = "attached"
    if incident is None:
        window = timedelta(minutes=settings.reopen_window_minutes)
        incident = _recently_resolved(session, service, at - window)
        if incident is not None:
            minutes = round((at - incident.resolved_at).total_seconds() / 60)
            incidents.change_status(
                session, incident, "open", ACTOR, at,
                message=f"Reopened: {alertname} fired again {minutes} min after the incident was resolved",
            )
            action = "reopened"
        else:
            incident = incidents.new_incident(
                session, title=_title(service, summary), service=service,
                severity=result.severity, summary=alert.annotations.get("description"),
                started_at=alert.starts_at, detected_at=alert.starts_at, actor=ACTOR,
                source="alertmanager", dedup_key=service, reason=result.reason,
            )
            session.flush()  # a concurrent duplicate fails here (unique index)
            action = "created"

    incident.alerts.append(IncidentAlert(
        fingerprint=alert.fingerprint, alertname=alertname, status="firing",
        category=result.category, severity=result.severity, labels=alert.labels,
        annotations=alert.annotations, starts_at=alert.starts_at, ends_at=None,
        last_seen_at=at,
    ))
    incidents.add_event(incident, "alert_firing", f"{alertname} firing: {summary}", ACTOR, at)

    # Detection time = the earliest alert. The problem can't have started after it.
    if incident.detected_at is None or alert.starts_at < incident.detected_at:
        incident.detected_at = alert.starts_at
    if incident.started_at > incident.detected_at:
        incident.started_at = incident.detected_at

    if action != "created" and worse(result.severity, incident.severity):
        incidents.change_severity(incident, result.severity, ACTOR, at,
                                  reason=f"raised: {result.reason}")
    incident.updated_at = at
    session.flush()  # the same new alert in two concurrent webhooks fails here
    return WebhookResult(fingerprint=alert.fingerprint, alertname=alertname, action=action,
                         incident_id=incident.id)


def _resolved(session: Session, alert: AlertmanagerAlert, at: datetime) -> WebhookResult:
    alertname = alert.labels["alertname"]
    existing = _find_alert(session, alert)
    if existing is None:
        # E.g. it fired before the webhook existed, or while incident-manager was down.
        return WebhookResult(fingerprint=alert.fingerprint, alertname=alertname,
                             action="resolved_unknown", incident_id=None)
    existing.last_seen_at = at
    if existing.status == "resolved":
        return WebhookResult(fingerprint=alert.fingerprint, alertname=alertname,
                             action="already_resolved", incident_id=existing.incident_id)

    existing.status = "resolved"
    existing.ends_at = alert.ends_at or at
    incident = session.get(Incident, existing.incident_id, with_for_update=True)
    incidents.add_event(incident, "alert_resolved", f"{alertname} resolved", ACTOR, at)
    incident.updated_at = at

    if incident.status in ACTIVE_STATUSES and all(a.status == "resolved" for a in incident.alerts):
        last_clear = max(a.ends_at for a in incident.alerts)
        incidents.change_status(session, incident, "resolved", ACTOR, at,
                                message="Auto-resolved: all alerts cleared",
                                resolved_at=last_clear)
    return WebhookResult(fingerprint=alert.fingerprint, alertname=alertname,
                         action="resolved", incident_id=incident.id)


def _process(session: Session, payload: AlertmanagerWebhook, settings: Settings) -> list[WebhookResult]:
    at = incidents.now()
    results = []
    for alert in payload.alerts:
        if alert.status == "firing":
            results.append(_firing(session, alert, settings, at))
        else:
            results.append(_resolved(session, alert, at))
    return results


def ingest(session: Session, payload: AlertmanagerWebhook, settings: Settings) -> list[WebhookResult]:
    """Process one notification in one transaction (all alerts, or none)."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            results = _process(session, payload, settings)
            for r in results:
                incidents.after_commit(session, lambda a=r.action: WEBHOOK_ALERTS.labels(a).inc())
            incidents.commit(session)
        except IntegrityError:
            incidents.rollback(session)
            if attempt == MAX_ATTEMPTS:
                raise
            logger.info("Concurrent webhook for the same incident; retrying (attempt %d)", attempt)
            continue
        for r in results:
            logger.info("Alert %s (%s): %s -> incident %s", r.alertname, r.fingerprint, r.action,
                        r.incident_id, extra={"incident_id": str(r.incident_id) if r.incident_id else None})
        return results
    raise AssertionError("unreachable")
