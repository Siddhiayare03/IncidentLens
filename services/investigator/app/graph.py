"""The investigation workflow, as a LangGraph state graph (method "rules-v1").

    START -> triage -> collect -+-> hypothesize -+-> verify -> decide -> report -> END
                                |                |               ^
                                +-- nothing -----+-- no rule ----+
                                    abnormal         fired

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
    report: RcaReport
    steps: Annotated[list[str], operator.add]   # the path taken, for the logs and tests


def _deps(config: RunnableConfig) -> dict[str, Any]:
    """settings, http, kube: passed per run, so the graph itself is built only once."""
    return config["configurable"]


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

    rca = RcaReport(
        incident_id=state["incident_id"], service=bundle.service, method=METHOD,
        conclusion="root_cause" if root else "inconclusive", summary=summary,
        root_cause=root, contributing=state.get("contributing", []),
        alternatives=state.get("alternatives", []), ruled_out=state.get("ruled_out", []),
        missing_sources=missing, window=bundle.window, generated_at=state["now"],
        duration_seconds=round(time.perf_counter() - state["started"], 3),
        evidence=bundle.evidence, errors=bundle.errors,
    )
    return {"report": rca, "steps": ["report"]}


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


def build_graph():
    graph = StateGraph(InvestigationState)
    graph.add_node("triage", triage)
    graph.add_node("collect", collect)
    graph.add_node("hypothesize", hypothesize)
    graph.add_node("verify", verify)
    graph.add_node("decide", decide)
    graph.add_node("report", report)
    graph.add_edge(START, "triage")
    graph.add_edge("triage", "collect")
    graph.add_conditional_edges("collect", after_collect, ["hypothesize", "decide"])
    graph.add_conditional_edges("hypothesize", after_hypothesize, ["verify", "decide"])
    graph.add_edge("verify", "decide")
    graph.add_edge("decide", "report")
    graph.add_edge("report", END)
    return graph.compile()


GRAPH = build_graph()


async def investigate(incident_id: UUID, *, settings, http, kube,
                      now: datetime | None = None) -> tuple[RcaReport, list[str]]:
    """Run the whole workflow for one incident: (report, steps taken).

    Raises IncidentNotFound / httpx errors from triage, like collect_evidence.
    """
    state = await GRAPH.ainvoke(
        {"incident_id": incident_id, "now": now or datetime.now(timezone.utc),
         "started": time.perf_counter(), "steps": []},
        config={"configurable": {"settings": settings, "http": http, "kube": kube}},
    )
    rca: RcaReport = state["report"]
    logger.info("Investigation of incident %s: %s (%s) via %s", incident_id, rca.conclusion,
                rca.root_cause.cause if rca.root_cause else "-", " -> ".join(state["steps"]),
                extra={"incident_id": str(incident_id), "service": rca.service})
    return rca, state["steps"]
