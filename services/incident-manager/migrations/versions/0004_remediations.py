"""Remediations (C4): proposed fixes, their approval and outcome, and an append-only audit log.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10

Safe for existing data: two new tables, a trigger on the new audit table, and the event-kind
CHECK constraint replaced by a wider one (drop + create, as in 0002 and 0003). Code 0.9.0 keeps
working on this schema, so a rollback of the app alone is fine.

remediation_audit is append-only, enforced by the database: a trigger raises an error on
UPDATE or DELETE, whatever program tries. (TRUNCATE, used by the tests to empty the tables,
is a different statement and still works for the table owner.)
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

OLD_KINDS = ("kind IN ('created', 'status_changed', 'severity_changed', 'note', "
             "'alert_firing', 'alert_resolved', 'start_time_changed', 'rca_attached')")
NEW_KINDS = ("kind IN ('created', 'status_changed', 'severity_changed', 'note', "
             "'alert_firing', 'alert_resolved', 'start_time_changed', 'rca_attached', 'remediation')")

APPEND_ONLY_FUNCTION = """
CREATE FUNCTION remediation_audit_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'remediation_audit is append-only: % is not allowed', TG_OP;
END;
$$ LANGUAGE plpgsql
"""
APPEND_ONLY_TRIGGER = """
CREATE TRIGGER remediation_audit_append_only
BEFORE UPDATE OR DELETE ON remediation_audit
FOR EACH ROW EXECUTE FUNCTION remediation_audit_append_only()
"""


def upgrade() -> None:
    op.drop_constraint("ck_incident_events_kind", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_kind", "incident_events", NEW_KINDS)

    op.create_table(
        "remediations",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("incident_id", sa.Uuid(), sa.ForeignKey("incidents.id"), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("target", sa.String(63), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("rca_id", sa.Integer(), sa.ForeignKey("rca_reports.id"), nullable=True),
        sa.Column("proposed_by", sa.String(100), nullable=False),
        sa.Column("proposed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by", sa.String(100), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_comment", sa.Text(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome_summary", sa.Text(), nullable=True),
        sa.Column("outcome", postgresql.JSONB(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("action IN ('sync_app', 'restart_deployment')",
                           name="ck_remediations_action"),
        sa.CheckConstraint("status IN ('proposed', 'approved', 'running', 'rejected', 'expired', "
                           "'succeeded', 'failed', 'refused', 'dry_run')",
                           name="ck_remediations_status"),
        sa.CheckConstraint("source IN ('auto', 'manual')", name="ck_remediations_source"),
    )
    op.create_index("uq_remediations_active", "remediations", ["incident_id", "action", "target"],
                    unique=True,
                    postgresql_where=sa.text("status IN ('proposed', 'approved', 'running')"))
    op.create_index("ix_remediations_incident_id", "remediations", ["incident_id"])
    op.create_index("ix_remediations_status", "remediations", ["status"])

    op.create_table(
        "remediation_audit",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("remediation_id", sa.Integer(), sa.ForeignKey("remediations.id"), nullable=False),
        sa.Column("incident_id", sa.Uuid(), sa.ForeignKey("incidents.id"), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("step", sa.String(30), nullable=False),
        sa.Column("actor", sa.String(100), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False),
    )
    op.create_index("ix_remediation_audit_remediation_id", "remediation_audit", ["remediation_id"])
    op.execute(APPEND_ONLY_FUNCTION)
    op.execute(APPEND_ONLY_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER remediation_audit_append_only ON remediation_audit")
    op.execute("DROP FUNCTION remediation_audit_append_only()")
    op.drop_table("remediation_audit")
    op.drop_table("remediations")
    op.execute("DELETE FROM incident_events WHERE kind = 'remediation'")
    op.drop_constraint("ck_incident_events_kind", "incident_events", type_="check")
    op.create_check_constraint("ck_incident_events_kind", "incident_events", OLD_KINDS)
