"""Check an AI answer against the evidence, in plain code. "No citation, no claim."

Checks, in order:
  format    the answer is valid JSON in the LlmAnswer shape          -> else REJECT
  cause     root_cause is a catalogue key or "other" (with a description), and agrees with
            the conclusion (inconclusive means no root cause)         -> else REJECT
  claims    every claim cites evidence IDs that exist, and every number in it appears in
            the evidence it cites                                     -> else the CLAIM is removed
  grounded  the root cause cites at least one abnormal item, or the incident item when an
            alert opened the incident; its description's numbers are in that evidence
                                                                      -> else REJECT
  caps      confidence <= 0.95; <= 0.55 when a source the cause depends on is missing, or
            when only the alert backs it (the same caps as the rules) -> LOWERED
Smaller lists (contributing, rejected alternatives) lose entries with unknown causes or IDs.
The explanation may not contain numbers found in no evidence at all, else it is replaced.

Removed items are listed in the report with the reason, so invented facts stay visible.
"""

import json
import re
from dataclasses import dataclass, field

from pydantic import ValidationError

from app import rules
from app.evidence import Evidence, EvidenceBundle
from app.llm.schema import OTHER, LlmAnswer, RemovedClaim
from app.rules import ALERT_ONLY_CAP, MISSING_SOURCE_CAP, EvidenceView

MAX_CONFIDENCE = 0.95
KEY_SOURCES = frozenset({"kubernetes", "prometheus"})   # what an "other" cause relies on

_ID = re.compile(r"\bE\d+\b", re.IGNORECASE)
# A number standing on its own: "99", "99 %", "0.42", "137,". Not "5xx", "v0.2", "E12", "sha-1a2".
_CLAIM_NUMBER = re.compile(r"(?<![\w.\-])(\d+(?:\.\d+)?)(?![\w])")
_ANY_NUMBER = re.compile(r"\d+(?:\.\d+)?")


@dataclass
class GuardResult:
    accepted: bool
    answer: LlmAnswer | None = None          # cleaned (status used)
    failed_checks: list[str] = field(default_factory=list)
    removed: list[RemovedClaim] = field(default_factory=list)
    confidence_capped_from: float | None = None

    @property
    def reason(self) -> str | None:
        return "; ".join(self.failed_checks) or None


class AnswerFormatError(ValueError):
    pass


def parse_answer(text: str) -> LlmAnswer:
    """The reply text as an LlmAnswer, or AnswerFormatError saying what is wrong."""
    try:
        return LlmAnswer.model_validate(json.loads(text))
    except json.JSONDecodeError as exc:
        raise AnswerFormatError(f"the answer is not JSON ({exc.msg})") from exc
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "answer"
        raise AnswerFormatError(
            f"the answer does not match the required format ({exc.error_count()} problem(s); "
            f"first: {where}: {first['msg']})") from exc


# ------------------------------------------------------------------ numbers
def _evidence_numbers(items: list[Evidence]) -> set[float]:
    """Every number written in these items (title, summary, data), plus 0.x as percent."""
    numbers: set[float] = set()
    for item in items:
        text = " ".join([item.title, item.summary, json.dumps(item.data, default=str)])
        for match in _ANY_NUMBER.findall(text):
            value = float(match)
            numbers.add(value)
            if value <= 1.5:
                numbers.add(value * 100)   # 0.987 is also written as 98.7 %
    return numbers


def _matches(number: str, available: set[float]) -> bool:
    """True if `number` is one of them, as written or rounded to the same decimals."""
    decimals = len(number.split(".")[1]) if "." in number else 0
    value = float(number)
    return any(abs(round(candidate, decimals) - value) < 1e-9 for candidate in available)


def unsupported_numbers(text: str, items: list[Evidence]) -> list[str]:
    """Numbers in `text` that none of `items` contains. Evidence IDs are not numbers."""
    available = _evidence_numbers(items)
    found = _CLAIM_NUMBER.findall(_ID.sub(" ", text))
    return [n for n in dict.fromkeys(found) if not _matches(n, available)]


# ------------------------------------------------------------------ the checks
def _normalise(ids: list[str]) -> list[str]:
    return list(dict.fromkeys(i.strip().upper() for i in ids if i.strip()))


def check_answer(answer: LlmAnswer, bundle: EvidenceBundle) -> GuardResult:
    view = EvidenceView(bundle)
    by_id = {item.id: item for item in bundle.evidence}
    removed: list[RemovedClaim] = []

    # ---- cause
    failed = _cause_problems(answer)
    if failed:
        return GuardResult(accepted=False, failed_checks=failed)

    # ---- claims
    kept_claims = []
    for claim in answer.claims:
        ids = _normalise(claim.evidence)
        unknown = [i for i in ids if i not in by_id]
        reason = None
        if not ids:
            reason = "cites no evidence"
        elif unknown:
            reason = f"cites evidence that does not exist: {', '.join(unknown)}"
        else:
            bad = unsupported_numbers(claim.statement, [by_id[i] for i in ids])
            if bad:
                reason = f"mentions {', '.join(bad)}, which the cited evidence does not contain"
        if reason:
            removed.append(RemovedClaim(statement=claim.statement, evidence=claim.evidence, reason=reason))
        else:
            kept_claims.append(claim.model_copy(update={"evidence": ids}))

    # ---- root cause grounded in real signals
    root_ids = _normalise(answer.root_cause_evidence)
    unknown_root = [i for i in root_ids if i not in by_id]
    if unknown_root:
        removed.append(RemovedClaim(statement="(evidence for the root cause)", evidence=unknown_root,
                                    reason="these evidence IDs do not exist"))
    root_ids = [i for i in root_ids if i in by_id]
    capped_from = None
    confidence = answer.confidence
    if answer.conclusion == "root_cause":
        alert_ids = {view.incident_id} if view.incident_id and view.opening_alert else set()
        grounded = [i for i in root_ids if by_id[i].signal == "abnormal" or i in alert_ids]
        if not grounded:
            return GuardResult(accepted=False, removed=removed, failed_checks=[
                "grounded: the root cause cites no abnormal evidence and not the opening alert"])
        if answer.root_cause_description:
            bad = unsupported_numbers(answer.root_cause_description, [by_id[i] for i in root_ids])
            if bad:
                return GuardResult(accepted=False, removed=removed, failed_checks=[
                    f"grounded: the root cause description mentions {', '.join(bad)}, "
                    f"which its evidence does not contain"])
        # ---- caps, the same as the rules'
        rule = rules.RULES_BY_CAUSE.get(answer.root_cause or "")
        needed = rule.sources if rule else KEY_SOURCES
        limit = MAX_CONFIDENCE
        if needed & view.missing:
            limit = min(limit, MISSING_SOURCE_CAP)
        if set(grounded) <= alert_ids and len(root_ids) == len(grounded):
            limit = min(limit, ALERT_ONLY_CAP)
        if confidence > limit:
            capped_from, confidence = confidence, limit

    # ---- the smaller lists
    contributing = []
    for cause in answer.contributing:
        if cause in rules.RULES_BY_CAUSE and cause != answer.root_cause:
            contributing.append(cause)
        else:
            removed.append(RemovedClaim(statement=f"contributing cause {cause!r}", evidence=[],
                                        reason="not a cause key from the catalogue"))
    alternatives = []
    for alt in answer.rejected_alternatives:
        ids = _normalise(alt.evidence)
        if alt.cause not in rules.RULES_BY_CAUSE and alt.cause != OTHER:
            removed.append(RemovedClaim(statement=f"rejected alternative {alt.cause!r}: {alt.reason}",
                                        evidence=alt.evidence, reason="not a cause key from the catalogue"))
        elif any(i not in by_id for i in ids):
            removed.append(RemovedClaim(statement=f"rejected alternative {alt.cause!r}: {alt.reason}",
                                        evidence=alt.evidence, reason="cites evidence that does not exist"))
        else:
            alternatives.append(alt.model_copy(update={"evidence": ids}))

    explanation = answer.explanation
    bad = unsupported_numbers(explanation, bundle.evidence)
    if bad:
        removed.append(RemovedClaim(statement=explanation, evidence=[],
                                    reason=f"explanation mentions {', '.join(bad)}, found in no evidence"))
        explanation = "[Removed by the guard: it contained numbers found in no evidence.]"

    cleaned = answer.model_copy(update={
        "claims": kept_claims, "root_cause_evidence": root_ids, "confidence": confidence,
        "contributing": contributing, "rejected_alternatives": alternatives,
        "explanation": explanation,
    })
    return GuardResult(accepted=True, answer=cleaned, removed=removed,
                       confidence_capped_from=capped_from)


def _cause_problems(answer: LlmAnswer) -> list[str]:
    cause = answer.root_cause
    if answer.conclusion == "root_cause" and not cause:
        return ["cause: the conclusion is root_cause but no cause is named"]
    if answer.conclusion == "inconclusive" and cause:
        return ["cause: an inconclusive answer cannot name a root cause"]
    if cause and cause != OTHER and cause not in rules.RULES_BY_CAUSE:
        return [f"cause: {cause!r} is not in the catalogue (and not 'other')"]
    if cause == OTHER and len((answer.root_cause_description or "").strip()) < 10:
        return ["cause: 'other' needs a root_cause_description"]
    return []
