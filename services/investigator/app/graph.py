"""The investigation workflow, as a LangGraph state graph (method "rules-v1").

    START -> triage -> collect -+-> hypothesize -+-> verify -> decide -+-> ask_ai -+-> check_ai -> report -> END
                                |                |               ^     |           |                 ^
                                +-- nothing -----+-- no rule ----+     |           +-- no answer ----+
                                    abnormal         fired             +-- AI off (LLM_PROVIDER=none) +

The rules decide (triage ... decide). Then, if an AI provider is set (LLM_PROVIDER, 5.3), the
AI gives a second opinion on the same evidence (ask_ai) and plain code checks it (check_ai).
The rules' conclusion stays the official one; the report shows the AI's next to it, and
whether they agree. Any AI problem (no key, over budget, error, bad answer) only means the
report says so: the investigation itself never fails because of the AI.

Each node is a small function that reads the shared state and returns the keys it adds.
LangGraph runs them in order and follows the conditional edges (the shortcuts above).

Why a graph for plain rules? Milestone 5.3 adds an LLM step that suggests and checks
hypotheses. With the steps already split into nodes, that is one more node and an edge,
not a rewrite, and the rule-based path stays as the baseline to compare the LLM against.

Read-only like the collectors: nothing here changes the cluster. Storing the finished
report in incident-manager is done by the caller (app/routes.py), outside the graph.
"""

import logging
import operator
import time
from datetime import datetime, timezone
from typing import Annotated, Any, TypedDict
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app import rules
from app.collect import collect_for_incident
from app.collectors.incident import fetch_incident
from app.evidence import EvidenceBundle
from app.llm.client import LlmError, LlmReply, LlmSetup
from app.llm.guard import AnswerFormatError, check_answer, parse_answer
from app.llm.prompt import PromptContext, build_request
from app.llm.schema import Agreement, LlmAnswer, LlmRun
from app.metrics import (LLM_AGREEMENT, LLM_CALLS, LLM_COST, LLM_DURATION, LLM_REMOVED_CLAIMS,
                         LLM_TOKENS)
from app.report import Hypothesis, RcaReport, RuledOut
from app.rules import ACCEPT, EvidenceView

logger = logging.getLogger(__name__)

METHOD = "rules-v1"
# Without these two, the rules have too little to stand on.
KEY_SOURCES = ("kubernetes", "prometheus")


class InvestigationState(TypedDict, total=False):
    incident_id: UUID
    now: datetime
    started: float
    incident: dict[str, Any]
    candidates: list[str]          # causes worth checking for this service
    bundle: EvidenceBundle
    triggered: list[dict[str, Any]]   # {"cause", "ids"} from hypothesize
    hypotheses: list[Hypothesis]
    ruled_out: list[RuledOut]
    root_cause: Hypothesis | None
    contributing: list[Hypothesis]
    alternatives: list[Hypothesis]
    reason: str                    # why the decision came out as it did
    llm_reply: LlmReply            # the AI's raw answer, from ask_ai
    llm_latency: float
    llm: LlmRun                    # the AI step's outcome, from ask_ai or check_ai
    report: RcaReport
    steps: Annotated[list[str], operator.add]   # the path taken, for the logs and tests


def _deps(config: RunnableConfig) -> dict[str, Any]:
    """settings, http, kube, llm: passed per run, so the graph itself is built only once."""
    return config["configurable"]


def _llm(config: RunnableConfig) -> LlmSetup | None:
    return config["configurable"].get("llm")


# ------------------------------------------------------------------ nodes
async def triage(state: InvestigationState, config: RunnableConfig) -> dict:
    """Read the incident and decide which causes are worth checking for its service."""
    deps = _deps(config)
    incident = await fetch_incident(deps["http"], deps["settings"], state["incident_id"])
    candidates = [rule.cause for rule in rules.rules_for(incident["service"])]
    return {"incident": incident, "candidates": candidates, "steps": ["triage"]}


async def collect(state: InvestigationState, config: RunnableConfig) -> dict:
    """Run the evidence collectors (5.1) for the incident."""
    deps = _deps(config)
    bundle = await collect_for_incident(state["incident"], deps["settings"], deps["http"],
                                        deps["kube"], now=state["now"])
    return {"bundle": bundle, "steps": ["collect"]}


def hypothesize(state: InvestigationState) -> dict:
    """Ask every candidate rule: did your cause leave its typical trace?"""
    view = EvidenceView(state["bundle"])
    triggered = []
    for cause in state["candidates"]:
        ids = rules.unique_ids(rules.RULES_BY_CAUSE[cause].detect(view))
        if ids:
            triggered.append({"cause": cause, "ids": ids})
    return {"triggered": triggered, "steps": ["hypothesize"]}


def verify(state: InvestigationState) -> dict:
    """Weigh each hypothesis against the rest of the evidence; note what rules causes out."""
    view = EvidenceView(state["bundle"])
    hypotheses, fired = [], set()
    for item in state["triggered"]:
        rule = rules.RULES_BY_CAUSE[item["cause"]]
        fired.add(rule.cause)
        supporting = rules.unique_ids(rule.support(view) + rules.alert_support(rule, view),
                                      exclude=item["ids"])
        contradicting = rules.unique_ids(rule.contradict(view), exclude=item["ids"] + supporting)
        hypotheses.append(Hypothesis(
            cause=rule.cause, title=rule.title, tier=rule.tier,
            explanation=rules.explain(rule, view, item["ids"]),
            confidence=rules.confidence(
                rule, supporting, contradicting, view.missing,
                alert_only=set(item["ids"]) == {view.incident_id} and not supporting),
            triggered_by=item["ids"], supporting=supporting, contradicting=contradicting,
            missing_sources=sorted(rule.sources & view.missing), runbook=rule.runbook,
            explains_opening_alert=rules.explains_opening_alert(rule, view),
        ))
    hypotheses.sort(key=lambda h: h.confidence, reverse=True)
    return {"hypotheses": hypotheses, "ruled_out": _ruled_out(state, view, fired),
            "steps": ["verify"]}


def _ruled_out(state: InvestigationState, view: EvidenceView, fired: set[str]) -> list[RuledOut]:
    out = []
    for cause in state["candidates"]:
        if cause in fired:
            continue
        rule = rules.RULES_BY_CAUSE[cause]
        against = rules.unique_ids(rule.contradict(view))
        if against:
            out.append(RuledOut(cause=cause, title=rule.title, evidence=against))
    return out


def decide(state: InvestigationState) -> dict:
    """Pick the root cause, or say the evidence isn't enough.

    A cause needs ACCEPT confidence. Then, in this order:
    - a mechanism (how it failed) beats a change (what set it off): when both are found, the
      change is reported as contributing, not as the root cause;
    - among mechanisms, one that explains the alert that OPENED the incident comes first: the
      incident is about that alert. (Two problems at once happen: a load test during a stuck
      rollout. Later alerts can join the same incident; the first one defines it.)
    - then the highest confidence.
    """
    bundle = state["bundle"]
    hypotheses = state.get("hypotheses", [])
    missing = {e.collector for e in bundle.errors}
    accepted = [h for h in hypotheses if h.confidence >= ACCEPT]
    mechanisms = sorted((h for h in accepted if h.tier == "mechanism"),
                        key=lambda h: (h.explains_opening_alert, h.confidence), reverse=True)
    changes = [h for h in accepted if h.tier == "change"]

    root, reason = None, ""
    if all(source in missing for source in KEY_SOURCES):
        reason = "both Kubernetes and Prometheus could not be read"
    elif not hypotheses and not any(e.signal == "abnormal" for e in bundle.evidence):
        reason = "no evidence is abnormal (the problem may be over, or the alert was a false alarm)"
    elif not hypotheses:
        reason = "the evidence shows a problem, but no known cause in the rule catalogue matches it"
    elif not accepted:
        best = hypotheses[0]
        reason = (f"the best candidate, {best.cause}, reached only {best.confidence:.0%} "
                  f"(needs {ACCEPT:.0%})")
        if best.missing_sources:
            reason += f"; it needs data from {', '.join(best.missing_sources)}, which could not be read"
    else:
        root = (mechanisms or changes)[0]

    contributing = [h for h in changes if root is not None and h is not root and root.tier == "mechanism"]
    alternatives = [h for h in hypotheses if h is not root and h not in contributing]
    return {"root_cause": root, "contributing": contributing, "alternatives": alternatives,
            "reason": reason, "steps": ["decide"]}


def report(state: InvestigationState) -> dict:
    """Put the conclusion and the evidence together in one document."""
    bundle = state["bundle"]
    root = state.get("root_cause")
    if root is not None:
        refs = ", ".join(root.triggered_by + root.supporting)
        summary = (f"Probable root cause: {root.title} ({root.cause}, confidence "
                   f"{root.confidence:.0%}; evidence {refs}).")
        if state.get("contributing"):
            summary += " Set off by: " + "; ".join(h.title for h in state["contributing"]) + "."
    else:
        summary = f"Inconclusive: {state['reason']}."
    missing = sorted({e.collector for e in bundle.errors})
    if missing:
        summary += f" Missing sources: {', '.join(missing)}."

    llm = state.get("llm") or LlmRun(status="skipped", provider="none", reason="LLM_PROVIDER is none")
    agreement = None
    if llm.status == "used" and llm.analysis is not None:
        agreement = compare(root.cause if root else None, llm.analysis)
    summary += _llm_sentence(llm, agreement)
    _record_llm_metrics(llm, agreement)

    rca = RcaReport(
        incident_id=state["incident_id"], service=bundle.service,
        method=f"{METHOD}+llm-{llm.provider}" if llm.status == "used" else METHOD,
        conclusion="root_cause" if root else "inconclusive", summary=summary,
        root_cause=root, contributing=state.get("contributing", []),
        alternatives=state.get("alternatives", []), ruled_out=state.get("ruled_out", []),
        missing_sources=missing, window=bundle.window, generated_at=state["now"],
        duration_seconds=round(time.perf_counter() - state["started"], 3),
        evidence=bundle.evidence, errors=bundle.errors, llm=llm, agreement=agreement,
    )
    return {"report": rca, "steps": ["report"]}


# ------------------------------------------------------------------ AI second opinion (5.3)
async def ask_ai(state: InvestigationState, config: RunnableConfig) -> dict:
    """Ask the AI for its own analysis of the same evidence. Never raises."""
    llm = _llm(config)
    bundle = state["bundle"]

    def skipped(why: str) -> dict:
        return {"llm": LlmRun(status="skipped", provider=llm.provider, model=llm.model, reason=why),
                "steps": ["ask_ai"]}

    if llm.client is None:
        return skipped(llm.unavailable or "no AI client")
    view = EvidenceView(bundle)
    if not any(e.signal == "abnormal" for e in bundle.evidence) and not view.opening_alert:
        return skipped("nothing abnormal to explain (no AI call made)")
    request = build_request(PromptContext(bundle=bundle, hypotheses=state.get("hypotheses", []),
                                          ruled_out=state.get("ruled_out", [])))
    if request.chars > llm.max_prompt_chars:
        return skipped(f"the request would be {request.chars} characters, over "
                       f"LLM_MAX_PROMPT_CHARS ({llm.max_prompt_chars})")
    if not llm.budget.try_acquire():
        return skipped(f"LLM_MAX_CALLS_PER_HOUR ({llm.budget.max_per_hour}) reached")

    started = time.perf_counter()
    try:
        reply = await llm.client.complete(request)
    except LlmError as exc:
        return {"llm": LlmRun(status="failed", provider=llm.provider, model=llm.model,
                              reason=exc.reason, input_tokens=exc.input_tokens,
                              output_tokens=exc.output_tokens, cost_usd=exc.cost_usd,
                              latency_seconds=round(time.perf_counter() - started, 3)),
                "steps": ["ask_ai"]}
    except Exception as exc:   # a bug or an SDK surprise must not fail the investigation
        logger.exception("The AI step failed unexpectedly for incident %s", state["incident_id"])
        return {"llm": LlmRun(status="failed", provider=llm.provider, model=llm.model,
                              reason=f"unexpected error: {type(exc).__name__}",
                              latency_seconds=round(time.perf_counter() - started, 3)),
                "steps": ["ask_ai"]}
    return {"llm_reply": reply, "llm_latency": round(time.perf_counter() - started, 3),
            "steps": ["ask_ai"]}


def check_ai(state: InvestigationState, config: RunnableConfig) -> dict:
    """Check the AI answer against the evidence (app/llm/guard.py)."""
    llm = _llm(config)
    reply = state["llm_reply"]
    common = {"provider": llm.provider, "model": reply.model, "input_tokens": reply.input_tokens,
              "output_tokens": reply.output_tokens, "tokens_estimated": reply.tokens_estimated,
              "cost_usd": reply.cost_usd, "latency_seconds": state["llm_latency"],
              "request_id": reply.request_id}
    try:
        answer = parse_answer(reply.text)
    except AnswerFormatError as exc:
        return {"llm": LlmRun(status="rejected", reason=str(exc), failed_checks=[f"format: {exc}"],
                              rejected_answer={"raw": reply.text[:4000]}, **common),
                "steps": ["check_ai"]}
    result = check_answer(answer, state["bundle"])
    if not result.accepted:
        return {"llm": LlmRun(status="rejected", reason=result.reason,
                              failed_checks=result.failed_checks, removed_claims=result.removed,
                              rejected_answer=answer.model_dump(mode="json"), **common),
                "steps": ["check_ai"]}
    return {"llm": LlmRun(status="used", analysis=result.answer, removed_claims=result.removed,
                          confidence_capped_from=result.confidence_capped_from, **common),
            "steps": ["check_ai"]}


def compare(rules_cause: str | None, answer: LlmAnswer) -> Agreement:
    """Do the rules and the AI name the same root cause?"""
    ai_cause = answer.root_cause if answer.conclusion == "root_cause" else None
    if rules_cause and ai_cause:
        return "agree" if rules_cause == ai_cause else "disagree"
    if ai_cause:
        return "llm_only"
    if rules_cause:
        return "rules_only"
    return "agree"   # both inconclusive


def _llm_sentence(llm: LlmRun, agreement: Agreement | None) -> str:
    """One sentence for the summary. Nothing when the AI is simply switched off."""
    label = f"AI second opinion ({llm.provider}, advisory)"
    if llm.status == "used" and llm.analysis is not None:
        ai = llm.analysis
        named = f"{ai.root_cause} ({ai.confidence:.0%})" if ai.root_cause else "inconclusive"
        text = {"agree": "agrees", "disagree": f"disagrees: suggests {named}",
                "llm_only": f"suggests {named}, where the rules found no cause",
                "rules_only": "is inconclusive"}[agreement or "agree"]
        sentence = f" {label}: {text}."
    elif llm.status in ("failed", "rejected"):
        sentence = f" {label} {llm.status}: {llm.reason}."
    elif llm.status == "skipped" and llm.provider != "none":
        sentence = f" {label} skipped: {llm.reason}."
    else:
        sentence = ""
    return sentence[:600]


def _record_llm_metrics(llm: LlmRun, agreement: Agreement | None) -> None:
    if llm.provider == "none":
        return
    LLM_CALLS.labels(llm.provider, llm.status).inc()
    if llm.input_tokens:
        LLM_TOKENS.labels(llm.provider, "input").inc(llm.input_tokens)
    if llm.output_tokens:
        LLM_TOKENS.labels(llm.provider, "output").inc(llm.output_tokens)
    if llm.cost_usd:
        LLM_COST.labels(llm.provider).inc(llm.cost_usd)
    if llm.latency_seconds is not None:
        LLM_DURATION.labels(llm.provider).observe(llm.latency_seconds)
    if agreement:
        LLM_AGREEMENT.labels(agreement).inc()
    if llm.removed_claims:
        LLM_REMOVED_CLAIMS.labels(llm.provider).inc(len(llm.removed_claims))


# ------------------------------------------------------------------ edges
def after_collect(state: InvestigationState) -> str:
    """Nothing abnormal and no alert: no point asking the rules. Go straight to the decision.

    An alert counts: it is what Prometheus saw at the time, even when the other traces of an
    old incident are gone (Kubernetes deletes events after an hour).
    """
    bundle = state["bundle"]
    if any(e.signal == "abnormal" for e in bundle.evidence) or EvidenceView(bundle).opening_alert:
        return "hypothesize"
    return "decide"


def after_hypothesize(state: InvestigationState) -> str:
    return "verify" if state["triggered"] else "decide"


def after_decide(state: InvestigationState, config: RunnableConfig) -> str:
    """With LLM_PROVIDER=none the AI steps are not even entered: the 5.2 path, unchanged."""
    llm = _llm(config)
    return "ask_ai" if llm is not None and llm.provider != "none" else "report"


def after_ask_ai(state: InvestigationState) -> str:
    return "check_ai" if state.get("llm_reply") is not None else "report"


def build_graph(*, from_bundle: bool = False):
    """The workflow. from_bundle=True: start after collect, on evidence saved earlier (C3 replay)."""
    graph = StateGraph(InvestigationState)
    if not from_bundle:
        graph.add_node("triage", triage)
        graph.add_node("collect", collect)
    graph.add_node("hypothesize", hypothesize)
    graph.add_node("verify", verify)
    graph.add_node("decide", decide)
    graph.add_node("ask_ai", ask_ai)
    graph.add_node("check_ai", check_ai)
    graph.add_node("report", report)
    if from_bundle:
        graph.add_conditional_edges(START, after_collect, ["hypothesize", "decide"])
    else:
        graph.add_edge(START, "triage")
        graph.add_edge("triage", "collect")
        graph.add_conditional_edges("collect", after_collect, ["hypothesize", "decide"])
    graph.add_conditional_edges("hypothesize", after_hypothesize, ["verify", "decide"])
    graph.add_edge("verify", "decide")
    graph.add_conditional_edges("decide", after_decide, ["ask_ai", "report"])
    graph.add_conditional_edges("ask_ai", after_ask_ai, ["check_ai", "report"])
    graph.add_edge("check_ai", "report")
    graph.add_edge("report", END)
    return graph.compile()


GRAPH = build_graph()
REPLAY_GRAPH = build_graph(from_bundle=True)


async def run_graph(incident_id: UUID, *, settings, http, kube, llm: LlmSetup | None = None,
                    now: datetime | None = None) -> InvestigationState:
    """The whole workflow; returns its final state (the report, and everything before it)."""
    return await GRAPH.ainvoke(
        {"incident_id": incident_id, "now": now or datetime.now(timezone.utc),
         "started": time.perf_counter(), "steps": []},
        config={"configurable": {"settings": settings, "http": http, "kube": kube, "llm": llm}},
    )


async def investigate(incident_id: UUID, *, settings, http, kube, llm: LlmSetup | None = None,
                      now: datetime | None = None) -> tuple[RcaReport, list[str]]:
    """Run the whole workflow for one incident: (report, steps taken).

    `llm` is the AI set-up (app/llm/client.py, build_llm); None means no AI step.
    Raises IncidentNotFound / httpx errors from triage, like collect_evidence.
    """
    state = await run_graph(incident_id, settings=settings, http=http, kube=kube, llm=llm, now=now)
    rca: RcaReport = state["report"]
    logger.info("Investigation of incident %s: %s (%s) via %s; AI %s%s", incident_id,
                rca.conclusion, rca.root_cause.cause if rca.root_cause else "-",
                " -> ".join(state["steps"]), rca.llm.status if rca.llm else "-",
                f" ({rca.agreement})" if rca.agreement else "",
                extra={"incident_id": str(incident_id), "service": rca.service})
    return rca, state["steps"]


async def investigate_bundle(bundle: EvidenceBundle, *, llm: LlmSetup | None = None,
                             now: datetime | None = None) -> tuple[RcaReport, list[str]]:
    """Run the rules (and the AI step, if `llm` is given) on evidence collected earlier.

    The same nodes and edges as investigate(), minus triage and collect: nothing is read from
    the cluster, so the same bundle always gives the same answer. Used by the evaluation
    (app/evaluate.py) to replay frozen incidents offline.
    """
    state = await REPLAY_GRAPH.ainvoke(
        {"incident_id": bundle.incident_id, "now": now or bundle.collected_at,
         "started": time.perf_counter(), "bundle": bundle,
         "candidates": [rule.cause for rule in rules.rules_for(bundle.service)], "steps": []},
        config={"configurable": {"llm": llm}},
    )
    return state["report"], state["steps"]
