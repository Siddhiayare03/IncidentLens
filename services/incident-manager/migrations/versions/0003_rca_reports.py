"""RCA reports from the investigator, and the 'rca_attached' timeline event.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09

Safe for existing data: a new table, and the event-kind CHECK constraint replaced by a wider
one (drop + create, as in 0002). Code 0.7.0 keeps working on this schema, so a rollback of the
app alone is fine.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

OLD_KINDS = ("kind IN ('created', 'status_changed', 'severity_changed', 'note', "
             "'alert_firing', 'alert_resolved', 'start_time_changed')")
NEW_KINDS = ("kind IN ('created', 'status_changed', 'severity_changed', 'note', "
             "'alert_firing', 'alert_resolved', 'start_time_changed', 'rca_attached')")


def upgrade() -> None:
    op.drop_constraint("ck_incident_events_kind", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_kind", "incident_events", NEW_KINDS)

    op.create_table(
        "rca_reports",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("incident_id", sa.Uuid(),
                  sa.ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("method", sa.String(50), nullable=False),
        sa.Column("conclusion", sa.String(20), nullable=False),
        sa.Column("root_cause", sa.String(63), nullable=True),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("report", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint("conclusion IN ('root_cause', 'inconclusive')",
                           name="ck_rca_reports_conclusion"),
        sa.CheckConstraint("confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
                           name="ck_rca_reports_confidence"),
    )
    op.create_index("ix_rca_reports_incident_id", "rca_reports", ["incident_id"])


def downgrade() -> None:
    op.drop_table("rca_reports")
    # Timeline entries of the new kind can't satisfy the old constraint: remove them first.
    op.execute("DELETE FROM incident_events WHERE kind = 'rca_attached'")
    op.drop_constraint("ck_incident_events_kind", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_kind", "incident_events", OLD_KINDS)
