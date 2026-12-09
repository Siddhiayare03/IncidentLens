"""Who gives the AI second opinion: chosen with LLM_PROVIDER.

    none       (default) no AI at all: reports are rules-only, exactly as before 5.3.
    fake       scripted answers built from the evidence, inside this process. Free, no network.
               For demos and tests; every report says provider "fake".
    anthropic  the Claude API (paid). Needs ANTHROPIC_API_KEY; without one, the AI step is
               skipped and the report says why. Sends the redacted evidence to Anthropic.

All three return an `LlmReply` (the answer text) or raise `LlmError`. What the text says is
checked afterwards by app/llm/guard.py: a client is never trusted.
"""

import json
import logging
from dataclasses import dataclass
from typing import Any, Protocol

from app.config import Settings
from app.llm.budget import CallBudget, estimate_cost, estimate_tokens
from app.llm.prompt import LlmRequest
from app.llm.schema import OTHER, api_schema
from app.report import Hypothesis
from app.rules import ACCEPT

logger = logging.getLogger(__name__)


@dataclass
class LlmReply:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    tokens_estimated: bool = False
    cost_usd: float | None = None
    request_id: str | None = None


class LlmError(Exception):
    """No usable answer. `reason` goes into the report; tokens if the call was still billed."""

    def __init__(self, reason: str, *, input_tokens: int | None = None,
                 output_tokens: int | None = None, cost_usd: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd


class LlmClient(Protocol):
    provider: str
    model: str

    async def complete(self, request: LlmRequest) -> LlmReply: ...

    async def aclose(self) -> None: ...


# ------------------------------------------------------------------ fake
FAKE_SCRIPTS = ("auto", "disagree", "invented-evidence", "invented-number", "unknown-cause",
                "uncited-root", "overconfident", "malformed")


class FakeLlmClient:
    """Answers like a model would, from the request's context, without any network.

    Scripts (LLM_FAKE_SCRIPT), to show each path of the workflow:
      auto               agrees with the rules' best hypothesis, citing its evidence
      disagree           names a different cause (the next hypothesis, or "other")
      invented-evidence  auto + a claim citing E999 and one citing nothing   -> claims removed
      invented-number    auto + "memory reached 140 %" on real evidence       -> claim removed
      overconfident      auto with confidence 0.99                            -> capped to 0.95
      unknown-cause      root cause "cosmic_rays"                             -> answer rejected
      uncited-root       root cause backed only by "normal" evidence          -> answer rejected
      malformed          not JSON at all                                      -> answer rejected
    """

    provider = "fake"

    def __init__(self, script: str = "auto") -> None:
        if script not in FAKE_SCRIPTS:
            raise ValueError(f"unknown fake script {script!r}; use one of {', '.join(FAKE_SCRIPTS)}")
        self.script = script
        self.model = f"fake/{script}"

    async def complete(self, request: LlmRequest) -> LlmReply:
        if self.script == "malformed":
            text = "I think it is probably the database. (Not JSON: the guard must reject this.)"
        else:
            text = json.dumps(scripted_answer(self.script, request))
        return LlmReply(text=text, model=self.model, input_tokens=request.estimated_input_tokens,
                        output_tokens=estimate_tokens(text), tokens_estimated=True, cost_usd=0.0)

    async def aclose(self) -> None:
        return None


def _rank(hypotheses: list[Hypothesis]) -> list[Hypothesis]:
    """Like the rules' decision: accepted mechanisms first (opening alert, then confidence)."""
    accepted = [h for h in hypotheses if h.confidence >= ACCEPT]
    mechanisms = sorted((h for h in accepted if h.tier == "mechanism"),
                        key=lambda h: (h.explains_opening_alert, h.confidence), reverse=True)
    changes = [h for h in accepted if h.tier == "change"]
    return mechanisms + changes


def scripted_answer(script: str, request: LlmRequest) -> dict[str, Any]:
    context = request.context
    bundle = context.bundle
    by_id = {item.id: item for item in bundle.evidence}
    ranked = _rank(context.hypotheses)
    missing = sorted({error.collector for error in bundle.errors})
    root = ranked[0] if ranked else None
    if script == "disagree":
        others = [h for h in context.hypotheses if root is None or h.cause != root.cause]
        root = others[0] if others else None

    answer: dict[str, Any] = {
        "conclusion": "inconclusive", "root_cause": None, "root_cause_description": None,
        "root_cause_evidence": [], "confidence": 0.3, "claims": [], "contributing": [],
        "rejected_alternatives": [],
        "unknowns": [f"No data from {source}: it could not be read" for source in missing],
        "next_checks": [],
        "explanation": "(Scripted fake answer, not a real model.) ",
    }
    abnormal = [item.id for item in bundle.evidence if item.signal == "abnormal"]
    if root is None and script == "disagree" and abnormal:
        item = by_id[abnormal[0]]
        answer.update(conclusion="root_cause", root_cause=OTHER, confidence=0.4,
                      root_cause_description=f"Something not in the catalogue, shown by: {item.title}",
                      root_cause_evidence=[item.id])
        answer["explanation"] += "No catalogue cause fits; the abnormal evidence is unexplained."
        answer["claims"] = [{"statement": item.summary[:600], "evidence": [item.id]}]
    elif root is None:
        answer["explanation"] += "No rule-based cause is strong enough, and nothing else stands out."
        answer["unknowns"].append("Which component failed first: no cause fits the abnormal evidence")
    else:
        cited = [i for i in root.triggered_by + root.supporting if i in by_id][:6]
        answer.update(conclusion="root_cause", root_cause=root.cause, confidence=root.confidence,
                      root_cause_evidence=cited)
        answer["claims"] = [{"statement": by_id[i].summary[:600], "evidence": [i]} for i in cited]
        answer["explanation"] += f"The evidence points to {root.title.lower()}: " + (
            by_id[cited[0]].summary[:400] if cited else "see the claims.")
        if root.tier == "mechanism":
            answer["contributing"] = [h.cause for h in ranked if h.tier == "change"][:5]
        if root.runbook:
            answer["next_checks"].append(f"Follow the runbook: {root.runbook}")
        answer["rejected_alternatives"] = [
            {"cause": h.cause, "reason": "Less support in the evidence than the chosen cause.",
             "evidence": (h.contradicting or h.triggered_by)[:5]}
            for h in context.hypotheses if h.cause != root.cause and h.cause not in answer["contributing"]
        ][:12]

    if script == "invented-evidence":
        answer["claims"].append({"statement": "The node ran out of disk space.", "evidence": ["E999"]})
        answer["claims"].append({"statement": "A deploy happened right before.", "evidence": []})
    elif script == "invented-number" and answer["root_cause_evidence"]:
        answer["claims"].append({"statement": "Memory reached 140 % of the limit.",
                                 "evidence": answer["root_cause_evidence"][:1]})
    elif script == "overconfident":
        answer["confidence"] = 0.99
    elif script == "unknown-cause":
        answer.update(conclusion="root_cause", root_cause="cosmic_rays",
                      root_cause_evidence=abnormal[:1] or answer["root_cause_evidence"])
    elif script == "uncited-root":
        quiet = [item.id for item in bundle.evidence if item.signal == "normal"][:2]
        answer.update(conclusion="root_cause", root_cause=root.cause if root else "oom",
                      root_cause_evidence=quiet)
    return answer


# ------------------------------------------------------------------ anthropic
class AnthropicLlmClient:
    """The Claude API through the official SDK. One request per investigation, no tools.

    Structured outputs make the answer follow LlmAnswer's JSON schema. The SDK retries once
    on temporary errors (connection problems, 408/409/429/5xx); anything else fails the AI
    step, never the investigation.
    """

    provider = "anthropic"

    def __init__(self, *, api_key: str, model: str, effort: str, max_output_tokens: int,
                 timeout_seconds: float, http_client: Any = None) -> None:
        import anthropic   # imported here so the other modes never load the SDK

        self._anthropic = anthropic
        self.model = model
        self.effort = effort
        self.max_output_tokens = max_output_tokens
        self.timeout_seconds = timeout_seconds
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout_seconds,
                                                max_retries=1, http_client=http_client)

    async def complete(self, request: LlmRequest) -> LlmReply:
        a = self._anthropic
        try:
            message = await self._client.messages.create(
                model=self.model,
                max_tokens=self.max_output_tokens,
                system=request.system,
                messages=[{"role": "user", "content": request.user}],
                output_config={"effort": self.effort,
                               "format": {"type": "json_schema", "schema": api_schema()}},
            )
        except a.APITimeoutError as exc:   # before APIConnectionError: it is a subclass of it
            raise LlmError(f"no answer within {self.timeout_seconds:g} s (timed out)") from exc
        except a.APIConnectionError as exc:
            raise LlmError("could not connect to the Anthropic API") from exc
        except a.AuthenticationError as exc:
            raise LlmError("the API key was not accepted (401): check ANTHROPIC_API_KEY") from exc
        except a.PermissionDeniedError as exc:
            raise LlmError("the API key may not use this model (403)") from exc
        except a.NotFoundError as exc:
            raise LlmError(f"model {self.model!r} was not found (404): check LLM_MODEL") from exc
        except a.RateLimitError as exc:
            raise LlmError("rate limited by the API (429), also after a retry") from exc
        except a.BadRequestError as exc:
            raise LlmError(f"the API rejected the request (400): {str(exc)[:300]}") from exc
        except a.APIStatusError as exc:
            raise LlmError(f"API error {exc.status_code}, also after a retry") from exc

        usage = message.usage
        tokens_in = usage.input_tokens + (getattr(usage, "cache_read_input_tokens", 0) or 0) \
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
        tokens_out = usage.output_tokens
        cost = estimate_cost(self.model, tokens_in, tokens_out)
        billed = {"input_tokens": tokens_in, "output_tokens": tokens_out, "cost_usd": cost}
        if message.stop_reason == "refusal":
            raise LlmError("the model declined to answer (refusal)", **billed)
        if message.stop_reason == "max_tokens":
            raise LlmError(f"the answer was cut off at LLM_MAX_OUTPUT_TOKENS "
                           f"({self.max_output_tokens})", **billed)
        text = next((block.text for block in message.content if block.type == "text"), None)
        if text is None:
            raise LlmError("the answer contained no text", **billed)
        return LlmReply(text=text, model=message.model or self.model, input_tokens=tokens_in,
                        output_tokens=tokens_out, cost_usd=cost,
                        request_id=getattr(message, "_request_id", None))

    async def aclose(self) -> None:
        await self._client.close()


# ------------------------------------------------------------------ set-up
@dataclass
class LlmSetup:
    """Everything the AI steps need, made once at start-up (app/main.py)."""

    provider: str
    model: str | None
    client: LlmClient | None
    budget: CallBudget
    max_prompt_chars: int
    unavailable: str | None = None   # why there is no client, for the report

    async def aclose(self) -> None:
        if self.client is not None:
            await self.client.aclose()


def build_llm(settings: Settings, http_client: Any = None) -> LlmSetup:
    """The configured client. Never fails start-up: a missing key means 'skipped', not a crash."""
    common = {"budget": CallBudget(settings.llm_max_calls_per_hour),
              "max_prompt_chars": settings.llm_max_prompt_chars}
    provider = settings.llm_provider
    if provider == "none":
        return LlmSetup(provider="none", model=None, client=None,
                        unavailable="LLM_PROVIDER is none", **common)
    if provider == "fake":
        client = FakeLlmClient(settings.llm_fake_script)
        return LlmSetup(provider="fake", model=client.model, client=client, **common)
    if settings.anthropic_api_key is None:
        logger.warning("LLM_PROVIDER is anthropic but ANTHROPIC_API_KEY is not set: "
                       "the AI second opinion will be skipped")
        return LlmSetup(provider="anthropic", model=settings.llm_model, client=None,
                        unavailable="ANTHROPIC_API_KEY is not set", **common)
    client = AnthropicLlmClient(
        api_key=settings.anthropic_api_key.get_secret_value(), model=settings.llm_model,
        effort=settings.llm_effort, max_output_tokens=settings.llm_max_output_tokens,
        timeout_seconds=settings.llm_timeout_seconds, http_client=http_client)
    return LlmSetup(provider="anthropic", model=settings.llm_model, client=client, **common)

