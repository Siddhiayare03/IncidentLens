"""Show the exact AI request for an incident, its size and its estimated cost. Sends NOTHING.

    python -m app.llm.preview <incident-id> [--summary-only]
    python -m app.llm.preview <incident-id> --fake-script invented-evidence

Runs the investigation with the AI switched off (read-only, the report is not stored), then
builds the request the `anthropic` provider would send: the same code path, minus the call.
Use it to read what would leave the cluster, and to price a paid run before deciding.

With --fake-script, the investigation runs with that scripted fake answer instead (offline,
nothing stored) and prints what the guard made of it: a safe way to watch each path.
Wrapper for the cluster: scripts/llm/show-prompt.ps1.
"""

import argparse
import asyncio
import sys
from uuid import UUID

import httpx2 as httpx

from app.collectors.kubernetes import kube_client_options
from app.config import Settings, get_settings
from app.graph import run_graph
from app.llm.budget import PRICES_PER_MTOK, CallBudget, estimate_cost
from app.llm.client import FAKE_SCRIPTS, FakeLlmClient, LlmSetup
from app.llm.prompt import PromptContext, build_request

# A typical answer: about 1 000 tokens of JSON plus the model's thinking. The upper bound is
# the most a call may cost: LLM_MAX_OUTPUT_TOKENS, all of it billed.
TYPICAL_OUTPUT_TOKENS = 3000


async def preview(incident_id: UUID, summary_only: bool, fake_script: str | None = None) -> int:
    settings = get_settings()
    llm = None
    if fake_script:
        llm = LlmSetup(provider="fake", model=f"fake/{fake_script}",
                       client=FakeLlmClient(fake_script), budget=CallBudget(1),
                       max_prompt_chars=settings.llm_max_prompt_chars)
    timeout = httpx.Timeout(settings.http_timeout_seconds)
    async with (
        httpx.AsyncClient(timeout=timeout) as http,
        httpx.AsyncClient(timeout=timeout, **kube_client_options(settings.kubernetes_api_url)) as kube,
    ):
        state = await run_graph(incident_id, settings=settings, http=http, kube=kube, llm=llm)
    print(render_fake(state) if fake_script else render(state, settings, summary_only))
    return 0


def render_fake(state) -> str:
    """What happened to a scripted fake answer: the AI part of the report, readable."""
    rca = state["report"]
    llm = rca.llm
    lines = [
        f"Incident:          {rca.incident_id} ({rca.service})",
        f"Rules (official):  {rca.root_cause.cause if rca.root_cause else 'inconclusive'}",
        f"Fake script:       {llm.model}",
        f"AI status:         {llm.status}" + (f" - {llm.reason}" if llm.reason else ""),
        f"Method:            {rca.method}",
        f"Agreement:         {rca.agreement or '-'}",
    ]
    if llm.analysis is not None:
        a = llm.analysis
        lines.append(f"AI root cause:     {a.root_cause or 'inconclusive'} ({a.confidence:.0%}"
                     + (f", capped from {llm.confidence_capped_from:.0%}" if llm.confidence_capped_from else "")
                     + f"), evidence {', '.join(a.root_cause_evidence) or '-'}")
        lines += [f"  kept claim:      {c.statement[:90]} [{', '.join(c.evidence)}]" for c in a.claims]
    lines += [f"  failed check:    {check}" for check in llm.failed_checks]
    lines += [f"  removed:         {c.statement[:60]!r} [{', '.join(c.evidence) or 'no IDs'}] - {c.reason}"
              for c in llm.removed_claims]
    lines.append(f"Summary:           {rca.summary}")
    lines.append("Nothing was stored and nothing left the pod (the fake runs inside it).")
    return "\n".join(lines)


def render(state, settings: Settings, summary_only: bool = False) -> str:
    """The request (unless summary_only) and its size and cost, as text."""
    request = build_request(PromptContext(bundle=state["bundle"],
                                          hypotheses=state.get("hypotheses", []),
                                          ruled_out=state.get("ruled_out", [])))
    lines = []
    if not summary_only:
        lines += ["=" * 30 + " SYSTEM (instructions, the same for every incident) " + "=" * 30,
                  request.system,
                  "=" * 30 + " USER (this incident; evidence after secret hiding) " + "=" * 30,
                  request.user, "=" * 100]

    model = settings.llm_model
    tokens_in = request.estimated_input_tokens
    rca = state["report"]
    abnormal = sum(e.signal == "abnormal" for e in rca.evidence)
    fits = request.chars <= settings.llm_max_prompt_chars
    lines += [
        f"Incident:          {rca.incident_id} ({rca.service})",
        f"Rules say:         {rca.root_cause.cause if rca.root_cause else 'inconclusive'}",
        f"Evidence items:    {len(rca.evidence)} ({abnormal} abnormal)",
        f"Request size:      {request.chars:,} characters, about {tokens_in:,} input tokens "
        f"(characters / 4; the API's own count differs a little)",
        f"Size limit:        LLM_MAX_PROMPT_CHARS = {settings.llm_max_prompt_chars:,} "
        f"({'within' if fits else 'OVER: it would be skipped'})",
    ]
    if model in PRICES_PER_MTOK:
        price_in, price_out = PRICES_PER_MTOK[model]
        typical = estimate_cost(model, tokens_in, TYPICAL_OUTPUT_TOKENS)
        worst = estimate_cost(model, tokens_in, settings.llm_max_output_tokens)
        lines += [
            f"Model and prices:  {model}: ${price_in:g} / ${price_out:g} per million input / output tokens",
            f"Estimated cost:    about ${typical:.3f} per investigation "
            f"({TYPICAL_OUTPUT_TOKENS:,} output tokens incl. thinking); at most ${worst:.3f} "
            f"(LLM_MAX_OUTPUT_TOKENS = {settings.llm_max_output_tokens:,})",
        ]
    else:
        lines.append(f"Model:             {model} (no price known here: no cost estimate)")
    lines.append("Nothing was sent: this is a preview.")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("incident_id", type=UUID)
    parser.add_argument("--summary-only", action="store_true", help="only the size and cost")
    parser.add_argument("--fake-script", choices=FAKE_SCRIPTS,
                        help="run with this scripted fake answer and show what the guard did")
    args = parser.parse_args()
    return asyncio.run(preview(args.incident_id, args.summary_only, args.fake_script))


if __name__ == "__main__":
    sys.exit(main())
