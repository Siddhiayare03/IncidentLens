"""Pydantic models: the shape of valid requests and responses.

These are the API's contract. They are separate from the database tables in
app/db_models.py, so the API can stay stable when the tables change.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

Severity = Literal["sev1", "sev2", "sev3", "sev4"]
Status = Literal["open", "acknowledged", "resolved", "closed"]
EventKind = Literal["created", "status_changed", "severity_changed", "note",
                    "alert_firing", "alert_resolved", "start_time_changed", "rca_attached",
                    "remediation"]
Source = Literal["manual", "alertmanager"]
AlertStatus = Literal["firing", "resolved"]
RcaConclusion = Literal["root_cause", "inconclusive"]

# Who made a change, e.g. "siddhi" or "alertmanager". Free text until there is real login.
Actor = Field(default="api", min_length=1, max_length=100, examples=["siddhi"])

# A clock can be slightly ahead; anything further in the future is a mistake.
MAX_CLOCK_SKEW = timedelta(minutes=5)


def check_not_in_future(value: datetime | None) -> datetime | None:
    if value is not None and value > datetime.now(timezone.utc) + MAX_CLOCK_SKEW:
        raise ValueError("started_at cannot be in the future")
    return value


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str


class ReadyResponse(BaseModel):
    status: Literal["ready"]
    service: str


class IncidentCreate(BaseModel):
    """What a client sends to open an incident."""

    title: str = Field(min_length=1, max_length=200, examples=["Payments returning 5xx"])
    # Same rules as a Kubernetes name: lowercase letters, digits and dashes.
    service: str = Field(min_length=1, max_length=63, pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$",
                         examples=["payments"])
    severity: Severity = Field(examples=["sev2"])
    summary: str | None = Field(default=None, max_length=5000)
    # When the problem began, if known (e.g. the alert's start time). Defaults to now.
    # AwareDatetime: the time must include a time zone, e.g. 2026-12-06T10:00:00Z.
    started_at: AwareDatetime | None = None
    actor: str = Actor

    @field_validator("started_at")
    @classmethod
    def not_in_future(cls, value: datetime | None) -> datetime | None:
        return check_not_in_future(value)


class IncidentUpdate(BaseModel):
    """A change of status, severity and/or start time. At least one is required."""

    status: Status | None = None
    severity: Severity | None = None
    # Correct when the problem really began (e.g. found in the logs): used for MTTD and MTTR.
    started_at: AwareDatetime | None = None
    actor: str = Actor

    @model_validator(mode="after")
    def something_to_change(self) -> "IncidentUpdate":
        if self.status is None and self.severity is None and self.started_at is None:
            raise ValueError("send at least one of: status, severity, started_at")
        return self

    @field_validator("started_at")
    @classmethod
    def not_in_future(cls, value: datetime | None) -> datetime | None:
        return check_not_in_future(value)


class NoteCreate(BaseModel):
    message: str = Field(min_length=1, max_length=5000, examples=["Rolled back to sha-1e80dcd"])
    actor: str = Actor


class Event(BaseModel):
    """One entry in an incident's timeline."""

    model_config = ConfigDict(from_attributes=True)  # can be built from a database row

    id: int
    at: datetime
    kind: EventKind
    message: str
    actor: str


class Incident(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    service: str
    summary: str | None
    severity: Severity
    status: Status
    source: Source
    started_at: datetime
    detected_at: datetime | None
    created_at: datetime
    acknowledged_at: datetime | None
    resolved_at: datetime | None
    closed_at: datetime | None
    updated_at: datetime


class Alert(BaseModel):
    """An Alertmanager alert attached to an incident."""

    model_config = ConfigDict(from_attributes=True)

    fingerprint: str
    alertname: str
    status: AlertStatus
    category: str
    severity: Severity
    labels: dict[str, str]
    annotations: dict[str, str]
    starts_at: datetime
    ends_at: datetime | None
    last_seen_at: datetime


class IncidentDetail(Incident):
    """One incident with its full timeline and its alerts."""

    events: list[Event]
    alerts: list[Alert]


class IncidentPage(BaseModel):
    """One page of a filtered list. total = how many match, across all pages."""

    items: list[Incident]
    total: int
    limit: int
    offset: int


# ---------- Statistics ----------

class DurationStats(BaseModel):
    count: int            # incidents that have both timestamps
    mean_seconds: float | None
    median_seconds: float | None   # half the incidents took less, half more
    p90_seconds: float | None      # 9 in 10 incidents took less
    max_seconds: float | None


class ExcludedIncident(BaseModel):
    """An incident left out of the statistics (config STATS_EXCLUSIONS), and why."""

    id: uuid.UUID
    title: str
    scope: Literal["all", "timing"]
    reason: str


class IncidentStats(BaseModel):
    days: int
    since: datetime
    total: int
    by_status: dict[str, int]
    by_severity: dict[str, int]
    by_source: dict[str, int]
    mttd: DurationStats   # mean time to detect:      started_at -> detected_at
    mtta: DurationStats   # mean time to acknowledge: detected_at -> acknowledged_at
    mttr: DurationStats   # mean time to recover:     started_at -> resolved_at
    include_excluded: bool    # true: raw numbers, the exclusions below were NOT applied
    excluded: list[ExcludedIncident]   # exclusions that apply to this window


# ---------- Alertmanager webhook (payload format version 4) ----------
# https://prometheus.io/docs/alerting/latest/configuration/#webhook_config
# Alertmanager uses camelCase names (startsAt); alias_generator maps them to snake_case.

class AlertmanagerAlert(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    status: AlertStatus
    labels: dict[str, str]
    annotations: dict[str, str] = {}
    starts_at: AwareDatetime
    # Firing alerts carry endsAt "0001-01-01T00:00:00Z" (no end yet): turned into None.
    ends_at: AwareDatetime | None = None
    generator_url: str = Field(default="", alias="generatorURL")
    fingerprint: str = Field(min_length=1, max_length=64)

    @field_validator("ends_at")
    @classmethod
    def zero_time_means_none(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.year < 2000:
            return None
        return value

    @field_validator("labels")
    @classmethod
    def has_alertname(cls, value: dict[str, str]) -> dict[str, str]:
        if not value.get("alertname"):
            raise ValueError("labels must include alertname")
        return value


class AlertmanagerWebhook(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    version: Literal["4"]
    status: AlertStatus
    receiver: str
    group_key: str = ""
    truncated_alerts: int = 0
    group_labels: dict[str, str] = {}
    common_labels: dict[str, str] = {}
    common_annotations: dict[str, str] = {}
    external_url: str = Field(default="", alias="externalURL")
    alerts: list[AlertmanagerAlert] = Field(min_length=1, max_length=1000)


WebhookAction = Literal["created", "attached", "reopened", "duplicate", "resolved",
                        "resolved_unknown", "already_resolved"]


class WebhookResult(BaseModel):
    fingerprint: str
    alertname: str
    action: WebhookAction
    incident_id: uuid.UUID | None


class WebhookResponse(BaseModel):
    processed: int
    results: list[WebhookResult]


# ---------- RCA reports (Milestone 5.2) ----------

# The whole report is stored as sent; this keeps one request from filling the database.
MAX_REPORT_BYTES = 512 * 1024


class RcaCreate(BaseModel):
    """A root cause analysis report, sent by the investigator (POST /incidents/{id}/rca)."""

    method: str = Field(min_length=1, max_length=50, examples=["rules-v1"])
    conclusion: RcaConclusion
    root_cause: str | None = Field(default=None, max_length=63, examples=["oom"])
    title: str | None = Field(default=None, max_length=200)
    confidence: float | None = Field(default=None, ge=0, le=1)
    summary: str = Field(min_length=1, max_length=5000)
    report: dict = Field(description="The full structured report (hypotheses, evidence...)")

    @model_validator(mode="after")
    def check_consistent(self) -> "RcaCreate":
        if self.conclusion == "root_cause" and not self.root_cause:
            raise ValueError("a root_cause conclusion must name the root_cause")
        if self.conclusion == "inconclusive" and self.root_cause:
            raise ValueError("an inconclusive report cannot name a root_cause")
        return self

    @field_validator("report")
    @classmethod
    def check_size(cls, value: dict) -> dict:
        if len(json.dumps(value)) > MAX_REPORT_BYTES:
            raise ValueError(f"report is larger than {MAX_REPORT_BYTES // 1024} KiB")
        return value


class RcaReport(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: uuid.UUID
    created_at: datetime
    method: str
    conclusion: RcaConclusion
    root_cause: str | None
    title: str | None
    confidence: float | None
    summary: str
    report: dict


# ---------- Remediations (C4) ----------
RemediationAction = Literal["sync_app", "restart_deployment"]
RemediationStatus = Literal["proposed", "approved", "running", "rejected", "expired",
                            "succeeded", "failed", "refused", "dry_run"]
RemediationOutcome = Literal["succeeded", "failed", "refused", "dry_run"]
# A person's name: letters, digits, dot, dash, underscore, space. It goes into the audit log.
PersonName = Field(min_length=2, max_length=100, pattern=r"^[A-Za-z0-9._\- ]+$", examples=["siddhi"])
MAX_OUTCOME_BYTES = 64 * 1024


class RemediationCreate(BaseModel):
    """A proposed fix. Allowed actions and targets: app/remediations.py (ALLOWLIST)."""

    action: RemediationAction
    target: str = Field(min_length=1, max_length=63, pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$",
                        examples=["orders"])
    reason: str = Field(min_length=5, max_length=2000,
                        examples=["RCA: bad_image (90 %); the app is paused and out of sync with Git"])
    rca_id: int | None = Field(default=None, ge=1, description="The RCA report this comes from")
    actor: str = PersonName


class RemediationDecision(BaseModel):
    """Approve or reject: who decided, and optionally why."""

    approver: str = PersonName
    comment: str | None = Field(default=None, max_length=2000)


class RemediationResult(BaseModel):
    """What the remediator reports when it is done."""

    outcome: RemediationOutcome
    summary: str = Field(min_length=1, max_length=2000)
    details: dict = Field(default_factory=dict,
                          description="Pre-checks, the steps taken, the recovery check")

    @field_validator("details")
    @classmethod
    def check_size(cls, value: dict) -> dict:
        if len(json.dumps(value)) > MAX_OUTCOME_BYTES:
            raise ValueError(f"details are larger than {MAX_OUTCOME_BYTES // 1024} KiB")
        return value


class RemediationAuditEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    at: datetime
    step: str
    actor: str
    message: str
    details: dict


class Remediation(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: uuid.UUID
    action: RemediationAction
    target: str
    status: RemediationStatus
    source: Literal["auto", "manual"]
    reason: str
    rca_id: int | None
    proposed_by: str
    proposed_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    decision_comment: str | None
    claimed_at: datetime | None
    finished_at: datetime | None
    outcome_summary: str | None
    outcome: dict | None
    updated_at: datetime


class RemediationDetail(Remediation):
    audit: list[RemediationAuditEntry]
