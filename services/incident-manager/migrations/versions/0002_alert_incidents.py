"""Incidents opened by Alertmanager: alerts table, deduplication, detection time.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06

The first change to a database that already holds data, so every step is safe for
existing rows:
- new columns are either nullable or have a default. The default on `source` stays, so
  the previous version of the code (which doesn't know the column) can still insert rows:
  a rollback of the app after this migration keeps working;
- the CHECK constraint on event kinds is replaced (drop + create) to allow new kinds.
  That's the reason for CHECK constraints instead of a Postgres ENUM type.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

OLD_KINDS = "kind IN ('created', 'status_changed', 'severity_changed', 'note')"
NEW_KINDS = ("kind IN ('created', 'status_changed', 'severity_changed', 'note', "
             "'alert_firing', 'alert_resolved', 'start_time_changed')")


def upgrade() -> None:
    # Existing incidents were all created through the API: they become source='manual'.
    op.add_column("incidents", sa.Column("source", sa.String(20), nullable=False,
                                         server_default="manual"))
    op.create_check_constraint("ck_incidents_source", "incidents",
                               "source IN ('manual', 'alertmanager')")
    op.add_column("incidents", sa.Column("dedup_key", sa.String(63), nullable=True))
    op.add_column("incidents", sa.Column("detected_at", sa.DateTime(timezone=True), nullable=True))
    # Partial unique index: only rows whose status is active take part in the uniqueness check.
    op.create_index("uq_incidents_active_dedup_key", "incidents", ["dedup_key"], unique=True,
                    postgresql_where=sa.text("status IN ('open', 'acknowledged')"))

    op.drop_constraint("ck_incident_events_kind", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_kind", "incident_events", NEW_KINDS)

    op.create_table(
        "incident_alerts",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("incident_id", sa.Uuid(),
                  sa.ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("alertname", sa.String(200), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("category", sa.String(20), nullable=False),
        sa.Column("severity", sa.String(10), nullable=False),
        sa.Column("labels", postgresql.JSONB(), nullable=False),
        sa.Column("annotations", postgresql.JSONB(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('firing', 'resolved')", name="ck_incident_alerts_status"),
        sa.UniqueConstraint("fingerprint", "starts_at",
                            name="uq_incident_alerts_fingerprint_starts_at"),
    )
    op.create_index("ix_incident_alerts_incident_id", "incident_alerts", ["incident_id"])


def downgrade() -> None:
    op.drop_table("incident_alerts")
    # Timeline entries of the new kinds can't satisfy the old constraint: remove them first.
    op.execute("DELETE FROM incident_events WHERE kind IN "
               "('alert_firing', 'alert_resolved', 'start_time_changed')")
    op.drop_constraint("ck_incident_events_kind", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_kind", "incident_events", OLD_KINDS)
    op.drop_index("uq_incidents_active_dedup_key", table_name="incidents")
    op.drop_column("incidents", "detected_at")
    op.drop_column("incidents", "dedup_key")
    op.drop_constraint("ck_incidents_source", "incidents", type_="check")
    op.drop_column("incidents", "source")
