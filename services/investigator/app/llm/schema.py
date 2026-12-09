"""The answer format the model must follow, and how the AI part shows up in the report.

`LlmAnswer` is sent to the API as a JSON schema (structured outputs), so the model can only
answer in this shape. Limits such as max_length can't be expressed in that schema; the SDK
leaves them out of the request and Pydantic enforces them here when the answer comes back.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

LlmStatus = Literal["used", "skipped", "failed", "rejected"]
# How the AI answer compares with the rules' (official) one.
#   agree      - same root cause, or both inconclusive
#   disagree   - both name a root cause, different ones
#   llm_only   - only the AI names a root cause (the rules were inconclusive)
#   rules_only - only the rules name one (the AI was inconclusive)
Agreement = Literal["agree", "disagree", "llm_only", "rules_only"]

OTHER = "other"   # a cause outside the rule catalogue; needs a description

_TEXT = 600       # longest single sentence we keep
_LIST = 12        # longest list we keep


class Claim(BaseModel):
    """One statement of fact, with the evidence IDs it rests on."""

    model_config = ConfigDict(extra="forbid")

    statement: str = Field(max_length=_TEXT)
    evidence: list[str] = Field(max_length=10, description="Evidence IDs, e.g. ['E3', 'E7']")


class Alternative(BaseModel):
    """A cause the model considered and rejected, and why."""

    model_config = ConfigDict(extra="forbid")

    cause: str = Field(max_length=63)
    reason: str = Field(max_length=_TEXT)
    evidence: list[str] = Field(max_length=10)


class LlmAnswer(BaseModel):
    """What the model returns. Every field is required, so nothing is silently left out."""

    model_config = ConfigDict(extra="forbid")

    conclusion: Literal["root_cause", "inconclusive"]
    root_cause: str | None = Field(
        max_length=63, description="A cause key from the catalogue, 'other', or null if inconclusive")
    root_cause_description: str | None = Field(
        max_length=_TEXT, description="Required when root_cause is 'other': what the cause is")
    root_cause_evidence: list[str] = Field(
        max_length=10, description="Evidence IDs that show the root cause")
    confidence: float = Field(ge=0, le=1)
    explanation: str = Field(max_length=2000)
    claims: list[Claim] = Field(max_length=_LIST)
    contributing: list[str] = Field(
        max_length=5, description="Cause keys that set the root cause off (e.g. recent_change)")
    rejected_alternatives: list[Alternative] = Field(max_length=_LIST)
    unknowns: list[str] = Field(max_length=_LIST, description="What the evidence can't tell")
    next_checks: list[str] = Field(max_length=_LIST, description="What a person should look at next")


class RemovedClaim(BaseModel):
    """A claim the guard took out, and why (so invented facts are visible, not just dropped)."""

    statement: str
    evidence: list[str]
    reason: str


class LlmRun(BaseModel):
    """The AI part of a report. Present on every report, also when the AI was not used."""

    status: LlmStatus
    provider: Literal["none", "fake", "anthropic"]
    model: str | None = None
    reason: str | None = Field(default=None, description="Why it was skipped, failed or rejected")
    analysis: LlmAnswer | None = Field(
        default=None, description="The answer after the guard's checks (status used)")
    rejected_answer: dict[str, Any] | None = Field(
        default=None, description="The answer as received, kept for review (status rejected)")
    failed_checks: list[str] = Field(default_factory=list)
    removed_claims: list[RemovedClaim] = Field(default_factory=list)
    confidence_capped_from: float | None = Field(
        default=None, description="The model's own confidence, if the guard lowered it")
    input_tokens: int | None = None
    output_tokens: int | None = None
    tokens_estimated: bool = Field(
        default=False, description="True for the fake: counted as characters / 4, nothing was sent")
    cost_usd: float | None = Field(default=None, description="Estimated spend for this call")
    latency_seconds: float | None = None
    request_id: str | None = Field(default=None, description="The API's request ID, for support")


def api_schema() -> dict[str, Any]:
    """LlmAnswer as the JSON schema sent to the API (structured outputs).

    The API rejects numeric and length limits and needs additionalProperties: false on every
    object, so those limits are removed here (they are still checked by Pydantic).
    """
    unsupported = {"maximum", "minimum", "exclusiveMaximum", "exclusiveMinimum", "maxLength",
                   "minLength", "maxItems", "minItems", "default", "title"}

    def clean(node: Any) -> Any:
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                if key in ("properties", "$defs"):   # names of fields / models: keep them all
                    out[key] = {name: clean(sub) for name, sub in value.items()}
                elif key not in unsupported:
                    out[key] = clean(value)
            if out.get("type") == "object":
                out["additionalProperties"] = False
            return out
        if isinstance(node, list):
            return [clean(value) for value in node]
        return node

    return clean(LlmAnswer.model_json_schema())
