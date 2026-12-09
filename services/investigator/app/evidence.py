"""Evidence: the facts an investigation is built on.

Every collector turns what it finds into Evidence items. Each item gets an ID (E1, E2, ...)
so a report can point at exactly what supports a claim ("memory rose to 98 % of the limit [E4]").
Later steps (rules in 5.2, the LLM in 5.3) may only use what is in the bundle: no evidence,
no claim.

`signal` is a first, simple judgement made by the collector itself:
  abnormal  - outside the usual range (an error ratio above 5 %, a restart, an OOM kill...)
  normal    - checked, and nothing unusual (also useful: it rules causes OUT)
  info      - context with no judgement (the incident itself, the deploy history)
"""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

Source = Literal["incident", "prometheus", "loki", "kubernetes", "tempo"]
Signal = Literal["abnormal", "normal", "info"]


class Evidence(BaseModel):
    """One fact, with where it came from and how to look it up again."""

    id: str = Field(description="E1, E2, ... in the order collected")
    source: Source
    kind: str = Field(description="What sort of fact, e.g. metric.memory or k8s.events")
    title: str
    summary: str = Field(description="One readable sentence with the key numbers")
    signal: Signal
    query: str | None = Field(default=None, description="The exact query or API path, to check it by hand")
    data: dict[str, Any] = Field(default_factory=dict, description="Compact structured details")


class EvidenceDraft(BaseModel):
    """What a collector returns: an Evidence item without its ID (the bundle numbers them)."""

    source: Source
    kind: str
    title: str
    summary: str
    signal: Signal
    query: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class CollectorError(BaseModel):
    """A source that could not be read. Reported, never hidden: missing evidence matters."""

    collector: str
    message: str


class TimeWindow(BaseModel):
    start: datetime
    end: datetime


class InvestigationRequest(BaseModel):
    incident_id: UUID


class EvidenceBundle(BaseModel):
    """Everything collected for one incident."""

    incident_id: UUID
    service: str
    window: TimeWindow
    collected_at: datetime
    evidence: list[Evidence]
    errors: list[CollectorError]

    @classmethod
    def build(
        cls,
        *,
        incident_id: UUID,
        service: str,
        window: TimeWindow,
        collected_at: datetime,
        drafts: list[EvidenceDraft],
        errors: list[CollectorError],
    ) -> "EvidenceBundle":
        """Number the drafts E1, E2, ... in the order given."""
        evidence = [
            Evidence(id=f"E{index}", **draft.model_dump())
            for index, draft in enumerate(drafts, start=1)
        ]
        return cls(
            incident_id=incident_id,
            service=service,
            window=window,
            collected_at=collected_at,
            evidence=evidence,
            errors=errors,
        )
