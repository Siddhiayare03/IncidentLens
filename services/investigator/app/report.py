"""The RCA report: what an investigation concludes, and the evidence behind it.

The conclusion always comes from the rules. Since 5.3 a report may also carry an AI second
opinion (`llm`), checked by app/llm/guard.py, and whether it agrees with the rules.

A report either names a probable root cause (`conclusion = "root_cause"`) or says it can't
(`"inconclusive"`). Every claim points at evidence IDs (E1, E2, ...) from the bundle, which
is included, so the report can be checked without re-running anything.

The report is stored in incident-manager (POST /incidents/{id}/rca); `stored_summary()` is
the small part of it that incident-manager keeps in its own columns.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.evidence import CollectorError, Evidence, TimeWindow
from app.llm.schema import Agreement, LlmRun

Conclusion = Literal["root_cause", "inconclusive"]
# mechanism: HOW the service failed (out of memory, image can't be pulled...).
# change:    WHAT set it off (a rollout, a chaos switch). Root cause only if no mechanism is found.
Tier = Literal["mechanism", "change"]


class Hypothesis(BaseModel):
    """One possible cause, with the evidence for and against it."""

    cause: str = Field(description="Key from the rule catalogue, e.g. oom or bad_image")
    title: str
    tier: Tier
    explanation: str = Field(description="Why the rule fired, from the evidence summaries")
    confidence: float = Field(ge=0, le=1)
    triggered_by: list[str] = Field(description="Evidence IDs that made the rule fire")
    supporting: list[str] = Field(description="Further evidence IDs that agree")
    contradicting: list[str] = Field(description="Evidence IDs that point the other way")
    missing_sources: list[str] = Field(
        default_factory=list, description="Sources this rule needs that could not be read")
    runbook: str | None = None
    explains_opening_alert: bool = Field(
        default=False, description="The alert that opened the incident is one this cause raises")


class RuledOut(BaseModel):
    """A cause that did not fire, and the evidence that speaks against it."""

    cause: str
    title: str
    evidence: list[str]


class RcaReport(BaseModel):
    incident_id: UUID
    service: str
    method: str = Field(description="How the conclusion was reached, e.g. rules-v1")
    conclusion: Conclusion
    summary: str = Field(description="One or two sentences for people")
    root_cause: Hypothesis | None
    contributing: list[Hypothesis] = Field(
        description="What set the root cause off (e.g. the rollout that enabled a memory leak)")
    alternatives: list[Hypothesis] = Field(description="Other causes that fired, less likely")
    ruled_out: list[RuledOut]
    missing_sources: list[str] = Field(description="Data sources that could not be read")
    window: TimeWindow
    generated_at: datetime
    duration_seconds: float
    evidence: list[Evidence]
    errors: list[CollectorError]
    # ---- 5.3: the AI second opinion. The fields above stay the rules' (official) answer.
    llm: LlmRun | None = Field(default=None, description="The AI step: used, skipped, failed or rejected")
    agreement: Agreement | None = Field(
        default=None, description="Rules vs AI root cause, when the AI answer was used")
    # ---- 5.4: who started it. Kept inside the stored report (incident-manager unchanged).
    trigger: Literal["manual", "auto"] = Field(
        default="manual", description="manual: POST /investigations. auto: the 5.4 loop (app/auto.py)")

    def stored_summary(self) -> dict:
        """The body of POST /incidents/{id}/rca: key fields, plus the whole report."""
        root = self.root_cause
        return {
            "method": self.method,
            "conclusion": self.conclusion,
            "root_cause": root.cause if root else None,
            "title": root.title if root else None,
            "confidence": root.confidence if root else None,
            "summary": self.summary,
            "report": self.model_dump(mode="json"),
        }


class InvestigationResult(RcaReport):
    """The response of POST /investigations: the report, and whether it was stored."""

    stored: bool = Field(description="True if incident-manager accepted the report")
    store_error: str | None = None
