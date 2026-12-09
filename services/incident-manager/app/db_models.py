"""Database tables, described as Python classes (SQLAlchemy ORM).

Four tables:
- incidents:        one row per incident (its current state).
- incident_events:  the timeline: one row per thing that happened to an incident.
- incident_alerts:  the Alertmanager alerts attached to an incident (Milestone 4.3).
- rca_reports:      root cause analysis reports from the investigator (Milestone 5.2).

These classes describe the tables for Python code. The tables themselves are created
and changed by the Alembic migrations in migrations/versions/. A test checks the two
never drift apart (tests/test_migrations.py).

Status and severity are stored as text with a CHECK constraint (not a Postgres ENUM
type): adding a value later is a simple migration that replaces the constraint.
"""

import uuid
from datetime import datetime

from sqlalchemy import (CheckConstraint, DateTime, Float, ForeignKey, Identity, Index, String, Text,
                        UniqueConstraint, text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

SEVERITIES = ("sev1", "sev2", "sev3", "sev4")
STATUSES = ("open", "acknowledged", "resolved", "closed")
SOURCES = ("manual", "alertmanager")
EVENT_KINDS = ("created", "status_changed", "severity_changed", "note",
               "alert_firing", "alert_resolved", "start_time_changed", "rca_attached")
ALERT_STATUSES = ("firing", "resolved")
RCA_CONCLUSIONS = ("root_cause", "inconclusive")
# Statuses in which an incident still needs attention. Alerts attach only to these.
ACTIVE_STATUSES = ("open", "acknowledged")


def _in(column: str, values: tuple[str, ...]) -> str:
    """SQL for a CHECK constraint: column IN ('a', 'b', ...)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    pass


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(200))
    service: Mapped[str] = mapped_column(String(63))
    summary: Mapped[str | None] = mapped_column(Text)
    # who opened it; the database default keeps older code versions working (migration 0002)
    source: Mapped[str] = mapped_column(String(20), default="manual", server_default="manual")
    # Deduplication key (the service name) for incidents opened by alerts; NULL for manual ones.
    # A partial unique index allows only ONE active incident per key (see __table_args__).
    dedup_key: Mapped[str | None] = mapped_column(String(63))
    severity: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20))
    # All times are stored with their time zone (TIMESTAMPTZ) and written in UTC.
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))       # problem began
    detected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # monitoring noticed
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))       # incident recorded
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    events: Mapped[list["IncidentEvent"]] = relationship(
        back_populates="incident",
        order_by="IncidentEvent.id",
        cascade="all, delete-orphan",
    )
    alerts: Mapped[list["IncidentAlert"]] = relationship(
        back_populates="incident",
        order_by="IncidentAlert.id",
        cascade="all, delete-orphan",
    )
    rca_reports: Mapped[list["RcaReport"]] = relationship(
        back_populates="incident",
        order_by="RcaReport.id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(_in("severity", SEVERITIES), name="ck_incidents_severity"),
        CheckConstraint(_in("status", STATUSES), name="ck_incidents_status"),
        CheckConstraint(_in("source", SOURCES), name="ck_incidents_source"),
        # Deduplication guarantee, enforced by the database itself: at most one open or
        # acknowledged incident per dedup_key, even if two webhooks arrive at the same moment.
        Index("uq_incidents_active_dedup_key", "dedup_key", unique=True,
              postgresql_where=text(_in("status", ACTIVE_STATUSES))),
        # The list endpoint filters by these and sorts by newest first.
        Index("ix_incidents_status", "status"),
        Index("ix_incidents_service", "service"),
        Index("ix_incidents_created_at", "created_at"),
    )


class IncidentEvent(Base):
    __tablename__ = "incident_events"

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)  # grows by 1: also the timeline order
    incident_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE")
    )
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str] = mapped_column(String(30))
    message: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(100))

    incident: Mapped[Incident] = relationship(back_populates="events")

    __table_args__ = (
        CheckConstraint(_in("kind", EVENT_KINDS), name="ck_incident_events_kind"),
        Index("ix_incident_events_incident_id", "incident_id"),
    )


class IncidentAlert(Base):
    """One Alertmanager alert attached to an incident.

    An alert is identified by Alertmanager's fingerprint (a hash of its labels) plus the
    time it started: the same alert firing again later is a new row.
    """

    __tablename__ = "incident_alerts"

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE")
    )
    fingerprint: Mapped[str] = mapped_column(String(64))
    alertname: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20))
    category: Mapped[str] = mapped_column(String(20))      # outage | degraded | risk
    severity: Mapped[str] = mapped_column(String(10))      # sev1..sev4, from classification
    labels: Mapped[dict] = mapped_column(JSONB)
    annotations: Mapped[dict] = mapped_column(JSONB)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # last notification

    incident: Mapped[Incident] = relationship(back_populates="alerts")

    __table_args__ = (
        CheckConstraint(_in("status", ALERT_STATUSES), name="ck_incident_alerts_status"),
        UniqueConstraint("fingerprint", "starts_at", name="uq_incident_alerts_fingerprint_starts_at"),
        Index("ix_incident_alerts_incident_id", "incident_id"),
    )


class RcaReport(Base):
    """One root cause analysis of an incident, as the investigator sent it.

    An incident can be investigated more than once (e.g. after more evidence came in): every
    report is kept, the newest is the current one. The few fields people filter and read are
    columns; the whole structured report (hypotheses, evidence...) is kept as JSONB.
    """

    __tablename__ = "rca_reports"

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    method: Mapped[str] = mapped_column(String(50))             # e.g. rules-v1
    conclusion: Mapped[str] = mapped_column(String(20))         # root_cause | inconclusive
    root_cause: Mapped[str | None] = mapped_column(String(63))  # cause key, e.g. oom
    title: Mapped[str | None] = mapped_column(String(200))
    confidence: Mapped[float | None] = mapped_column(Float)
    summary: Mapped[str] = mapped_column(Text)
    report: Mapped[dict] = mapped_column(JSONB)

    incident: Mapped[Incident] = relationship(back_populates="rca_reports")

    __table_args__ = (
        CheckConstraint(_in("conclusion", RCA_CONCLUSIONS), name="ck_rca_reports_conclusion"),
        CheckConstraint("confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
                        name="ck_rca_reports_confidence"),
        Index("ix_rca_reports_incident_id", "incident_id"),
    )
