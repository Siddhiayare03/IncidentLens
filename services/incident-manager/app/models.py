"""Pydantic models: the shape of valid requests and responses.

These are the API's contract. They are separate from the database tables in
app/db_models.py, so the API can stay stable when the tables change.
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

Severity = Literal["sev1", "sev2", "sev3", "sev4"]
Status = Literal["open", "acknowledged", "resolved", "closed"]
EventKind = Literal["created", "status_changed", "severity_changed", "note"]

# Who made a change, e.g. "siddhi" or "alertmanager". Free text until there is real login.
Actor = Field(default="api", min_length=1, max_length=100, examples=["siddhi"])

# A clock can be slightly ahead; anything further in the future is a mistake.
MAX_CLOCK_SKEW = timedelta(minutes=5)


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
        if value is not None and value > datetime.now(timezone.utc) + MAX_CLOCK_SKEW:
            raise ValueError("started_at cannot be in the future")
        return value


class IncidentUpdate(BaseModel):
    """A change of status and/or severity. At least one of the two is required."""

    status: Status | None = None
    severity: Severity | None = None
    actor: str = Actor

    @model_validator(mode="after")
    def something_to_change(self) -> "IncidentUpdate":
        if self.status is None and self.severity is None:
            raise ValueError("send at least one of: status, severity")
        return self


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
    started_at: datetime
    created_at: datetime
    acknowledged_at: datetime | None
    resolved_at: datetime | None
    closed_at: datetime | None
    updated_at: datetime


class IncidentDetail(Incident):
    """One incident with its full timeline."""

    events: list[Event]


class IncidentPage(BaseModel):
    """One page of a filtered list. total = how many match, across all pages."""

    items: list[Incident]
    total: int
    limit: int
    offset: int
