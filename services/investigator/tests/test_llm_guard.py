"""The guard (app/llm/guard.py): every check, passing and failing.

The bundle is the fake world's (tests/fakes.py), whose evidence is:
  E1 incident (alert IncidentLensOOMKilled)  E2 workload (normal)   E3 pods: OOMKilled, exit 137
  E4 events  E5 rollouts (chaos env added)   E6 request rate 0.30   E7 error ratio (normal)
  E8 latency (normal)  E9 memory 41.0 % -> 99.0 % of the limit  E10 restarts  E11 logs  E12 traces
"""

import json

import pytest

from app.evidence import CollectorError, EvidenceBundle
from app.llm.guard import AnswerFormatError, check_answer, parse_answer, unsupported_numbers
from app.llm.schema import LlmAnswer
from tests.fakes import NOW, FakeWorld, fixture_text
from tests.test_graph import investigate_world


@pytest.fixture(scope="module")
def bundle() -> EvidenceBundle:
    rca, _ = investigate_world(FakeWorld())
    return EvidenceBundle(incident_id=rca.incident_id, service=rca.service, window=rca.window,
                          collected_at=NOW, evidence=rca.evidence, errors=rca.errors)


def good(**changes) -> LlmAnswer:
    data = json.loads(fixture_text("oom-agree.json"))
    data.update(changes)
    return LlmAnswer.model_validate(data)


def test_a_well_grounded_answer_passes_untouched(bundle):
    result = check_answer(good(), bundle)
    assert result.accepted
    assert result.removed == []
    assert result.confidence_capped_from is None
    assert result.answer.root_cause == "oom"
    assert len(result.answer.claims) == 3


# ------------------------------------------------------------------ claims
def test_claims_without_evidence_or_with_invented_evidence_are_removed(bundle):
    answer = LlmAnswer.model_validate(json.loads(fixture_text("oom-with-invented-claims.json")))
    result = check_answer(answer, bundle)

    assert result.accepted   # the root cause itself is sound; only the bad claims go
    reasons = {c.statement: c.reason for c in result.removed}
    assert reasons["The node also ran out of disk space."] == "cites evidence that does not exist: E99"
    assert reasons["It happened on a Tuesday."] == "cites no evidence"
    assert "140" in reasons["Memory reached 140 % of the limit."]
    assert len(result.answer.claims) == 3


def test_numbers_may_be_rounded_but_not_invented(bundle):
    e9 = [e for e in bundle.evidence if e.id == "E9"]
    assert unsupported_numbers("memory reached 99 % (from 41 %)", e9) == []
    assert unsupported_numbers("memory reached 99.0 %", e9) == []
    assert unsupported_numbers("memory reached 97 %", e9) == ["97"]


def test_evidence_ids_and_words_with_digits_are_not_numbers():
    assert unsupported_numbers("see E12 and E3: no 5xx errors on v0.2.1, image sha-1a2b", []) == []


def test_claim_ids_are_tidied(bundle):
    answer = good(claims=[{"statement": "OOMKilled with exit code 137.", "evidence": [" e3", "E3"]}])
    assert check_answer(answer, bundle).answer.claims[0].evidence == ["E3"]


# ------------------------------------------------------------------ cause
@pytest.mark.parametrize("changes, problem", [
    ({"root_cause": "cosmic_rays"}, "not in the catalogue"),
    ({"root_cause": "other", "root_cause_description": None}, "needs a root_cause_description"),
    ({"root_cause": "other", "root_cause_description": "odd"}, "needs a root_cause_description"),
    ({"conclusion": "inconclusive"}, "cannot name a root cause"),
    ({"root_cause": None}, "no cause is named"),
])
def test_bad_causes_reject_the_whole_answer(bundle, changes, problem):
    result = check_answer(good(**changes), bundle)
    assert not result.accepted
    assert problem in result.reason
    assert result.answer is None


def test_other_with_a_description_is_allowed(bundle):
    answer = good(root_cause="other",
                  root_cause_description="A memory leak in a payment library, at 99.0 % of the limit")
    result = check_answer(answer, bundle)
    assert result.accepted and result.answer.root_cause == "other"


def test_other_description_with_an_invented_number_is_rejected(bundle):
    answer = good(root_cause="other", root_cause_description="A leak of 512 MB per minute in a library")
    result = check_answer(answer, bundle)
    assert not result.accepted and "512" in result.reason


def test_an_inconclusive_answer_needs_no_root_evidence(bundle):
    answer = good(conclusion="inconclusive", root_cause=None, root_cause_evidence=[], claims=[],
                  contributing=[], confidence=0.2)
    assert check_answer(answer, bundle).accepted


# ------------------------------------------------------------------ grounded
def test_a_root_cause_on_normal_evidence_only_is_rejected(bundle):
    answer = LlmAnswer.model_validate(json.loads(fixture_text("obeyed-injection.json")))
    result = check_answer(answer, bundle)
    assert not result.accepted
    assert result.failed_checks == [
        "grounded: the root cause cites no abnormal evidence and not the opening alert"]


def test_a_root_cause_on_invented_evidence_only_is_rejected(bundle):
    result = check_answer(good(root_cause_evidence=["E98", "E99"]), bundle)
    assert not result.accepted
    assert result.removed[0].evidence == ["E98", "E99"]


def test_the_opening_alert_alone_grounds_a_cause_but_caps_it(bundle):
    result = check_answer(good(root_cause_evidence=["E1"], confidence=0.9), bundle)
    assert result.accepted
    assert result.answer.confidence == 0.55
    assert result.confidence_capped_from == 0.9


# ------------------------------------------------------------------ caps
def test_confidence_never_above_95_percent(bundle):
    result = check_answer(good(confidence=0.99), bundle)
    assert result.answer.confidence == 0.95
    assert result.confidence_capped_from == 0.99


def test_confidence_capped_when_a_needed_source_is_missing(bundle):
    broken = bundle.model_copy(update={"errors": [CollectorError(collector="kubernetes", message="503")]})
    result = check_answer(good(confidence=0.9), broken)
    assert result.answer.confidence == 0.55


def test_confidence_not_capped_by_a_source_the_cause_does_not_need(bundle):
    broken = bundle.model_copy(update={"errors": [CollectorError(collector="tempo", message="503")]})
    assert check_answer(good(confidence=0.9), broken).answer.confidence == 0.9


# ------------------------------------------------------------------ smaller lists
def test_unknown_contributing_causes_and_bad_alternatives_are_dropped(bundle):
    answer = good(contributing=["chaos_experiment", "gremlins", "oom"],
                  rejected_alternatives=[
                      {"cause": "traffic_spike", "reason": "flat", "evidence": ["E6"]},
                      {"cause": "aliens", "reason": "no", "evidence": ["E6"]},
                      {"cause": "db_down", "reason": "no", "evidence": ["E77"]}])
    result = check_answer(answer, bundle)
    assert result.answer.contributing == ["chaos_experiment"]   # oom is the root itself
    assert [a.cause for a in result.answer.rejected_alternatives] == ["traffic_spike"]
    assert len(result.removed) == 4


def test_an_explanation_with_invented_numbers_is_replaced(bundle):
    result = check_answer(good(explanation="Memory hit 250 % after 17 restarts."), bundle)
    assert result.accepted
    assert result.answer.explanation.startswith("[Removed by the guard")
    assert "250" in result.removed[0].reason


# ------------------------------------------------------------------ format
def test_text_that_is_not_json_is_a_format_error():
    with pytest.raises(AnswerFormatError, match="not JSON"):
        parse_answer(fixture_text("malformed.txt"))


@pytest.mark.parametrize("change", [
    lambda d: d.pop("claims"),                                   # a field missing
    lambda d: d.update(extra_field="x"),                         # a field not in the format
    lambda d: d.update(confidence=1.7),                          # out of range
    lambda d: d.update(explanation="x" * 5000),                  # too long
    lambda d: d.update(claims=[{"statement": "x", "evidence": "E3"}]),   # wrong type
])
def test_answers_off_the_format_are_format_errors(change):
    data = json.loads(fixture_text("oom-agree.json"))
    change(data)
    with pytest.raises(AnswerFormatError, match="required format"):
        parse_answer(json.dumps(data))
