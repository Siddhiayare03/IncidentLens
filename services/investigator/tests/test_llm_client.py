"""The AI clients (app/llm/client.py).

The real Anthropic client is tested ONLY against a mocked network: the SDK's HTTP client gets
a MockTransport that plays the API, and real sockets are blocked for the whole module, so a
test that tried to reach the internet would fail instead of spending money.
"""

import json
import socket

import anthropic
import httpx2 as httpx
import pytest

from app.config import Settings
from app.evidence import EvidenceBundle, TimeWindow
from app.llm.client import AnthropicLlmClient, FakeLlmClient, LlmError, build_llm
from app.llm.prompt import PromptContext, build_request
from app.llm.schema import api_schema
from tests.conftest import run
from tests.fakes import INCIDENT_ID, NOW, fixture_text

API_KEY = "sk-ant-test-not-a-real-key-000000"


LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """Refuse every connection that would leave this machine.

    Loopback stays allowed: on Windows, asyncio's event loop talks to itself over a local
    socket pair.
    """
    real_connect = socket.socket.connect

    def guarded_connect(sock, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in LOOPBACK:
            raise AssertionError(f"a test tried to connect to {address}")
        return real_connect(sock, address)

    def refuse(address, *args, **kwargs):
        raise AssertionError(f"a test tried to connect to {address}")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


def test_the_network_guard_really_blocks():
    with pytest.raises(AssertionError, match="tried to connect"):
        socket.create_connection(("api.anthropic.com", 443))
    with pytest.raises(AssertionError, match="tried to connect"):
        socket.socket().connect(("160.79.104.10", 443))


def message(text: str, *, stop_reason: str = "end_turn", input_tokens: int = 12_000,
            output_tokens: int = 1_500) -> dict:
    """A Messages API response body, as the API sends it."""
    return {
        "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                    {"type": "text", "text": text}],
        "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
    }


class FakeApi:
    """Plays api.anthropic.com: answers each request with the next scripted response."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def body(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


def ok(text: str, **kwargs) -> httpx.Response:
    return httpx.Response(200, json=message(text, **kwargs), headers={"request-id": "req_test_1"})


def error(status: int, kind: str) -> httpx.Response:
    # retry-after-ms: 0 keeps the SDK's one retry instant in tests.
    return httpx.Response(status, json={"type": "error", "error": {"type": kind, "message": kind}},
                          headers={"retry-after-ms": "0"})


def client_for(api: FakeApi, **overrides) -> AnthropicLlmClient:
    options = {"api_key": API_KEY, "model": "claude-opus-5-5", "effort": "medium",
               "max_output_tokens": 8000, "timeout_seconds": 60.0}
    options.update(overrides)
    http = anthropic.DefaultAsyncHttpxClient(transport=httpx.MockTransport(api))
    return AnthropicLlmClient(http_client=http, **options)


@pytest.fixture
def request_():
    bundle = EvidenceBundle(incident_id=INCIDENT_ID, service="payments",
                            window=TimeWindow(start=NOW, end=NOW), collected_at=NOW,
                            evidence=[], errors=[])
    return build_request(PromptContext(bundle=bundle))


ANSWER = fixture_text("oom-agree.json")


# ------------------------------------------------------------------ the request
def test_one_request_with_structured_output_and_no_tools(request_):
    api = FakeApi(ok(ANSWER))
    reply = run(client_for(api).complete(request_))

    assert len(api.requests) == 1
    sent = api.requests[0]
    assert sent.method == "POST" and sent.url.path == "/v1/messages"
    assert sent.headers["authorization"] == f"Bearer {API_KEY}"   # SDK 2.x sends the key this way
    body = api.body()
    assert body["model"] == "claude-opus-5-5"
    assert body["max_tokens"] == 8000
    assert body["system"] == request_.system
    assert body["messages"] == [{"role": "user", "content": request_.user}]
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"] == {"type": "json_schema", "schema": api_schema()}
    assert "tools" not in body and "thinking" not in body   # no tools; Opus 5.5 always thinks
    assert reply.text == ANSWER


def test_tokens_cost_and_request_id_come_from_the_response(request_):
    reply = run(client_for(FakeApi(ok(ANSWER, input_tokens=12_000, output_tokens=1_500))).complete(request_))
    assert (reply.input_tokens, reply.output_tokens) == (12_000, 1_500)
    assert reply.tokens_estimated is False
    assert reply.cost_usd == pytest.approx(12_000 * 4 / 1e6 + 1_500 * 20 / 1e6)   # $0.078
    assert reply.request_id == "req_test_1"
    assert reply.model == "claude-opus-5-5"


def test_a_model_without_a_known_price_has_no_cost(request_):
    reply = run(client_for(FakeApi(ok(ANSWER)), model="claude-something-else").complete(request_))
    assert reply.cost_usd is None


def test_the_schema_has_no_limits_the_api_rejects():
    text = json.dumps(api_schema())
    for key in ("maxLength", "maximum", "minimum", "maxItems", '"default"'):
        assert key not in text

    def objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for value in node.values():
                yield from objects(value)
        elif isinstance(node, list):
            for value in node:
                yield from objects(value)
    found = list(objects(api_schema()))
    assert len(found) >= 3 and all(o["additionalProperties"] is False for o in found)
    assert set(api_schema()["required"]) == set(api_schema()["properties"])


# ------------------------------------------------------------------ unusable answers
def test_a_refusal_is_a_failure_but_its_tokens_are_counted(request_):
    api = FakeApi(ok("", stop_reason="refusal", input_tokens=9_000, output_tokens=10))
    with pytest.raises(LlmError, match="declined") as caught:
        run(client_for(api).complete(request_))
    assert caught.value.input_tokens == 9_000 and caught.value.cost_usd > 0


def test_an_answer_cut_off_at_max_tokens_is_a_failure(request_):
    with pytest.raises(LlmError, match="cut off"):
        run(client_for(FakeApi(ok('{"conclu', stop_reason="max_tokens"))).complete(request_))


# ------------------------------------------------------------------ errors and the one retry
@pytest.mark.parametrize("status, kind, expected", [
    (401, "authentication_error", "API key was not accepted"),
    (403, "permission_error", "may not use this model"),
    (404, "not_found_error", "was not found"),
    (400, "invalid_request_error", "rejected the request"),
])
def test_errors_that_a_retry_cannot_fix_fail_at_once(request_, status, kind, expected):
    api = FakeApi(error(status, kind))
    with pytest.raises(LlmError, match=expected):
        run(client_for(api).complete(request_))
    assert len(api.requests) == 1


@pytest.mark.parametrize("status, kind, expected", [
    (429, "rate_limit_error", "rate limited"),
    (529, "overloaded_error", "API error 529"),
    (500, "api_error", "API error 500"),
])
def test_temporary_errors_are_retried_once(request_, status, kind, expected):
    api = FakeApi(error(status, kind), error(status, kind))
    with pytest.raises(LlmError, match=expected):
        run(client_for(api).complete(request_))
    assert len(api.requests) == 2


def test_a_temporary_error_then_success_gives_the_answer(request_):
    api = FakeApi(error(529, "overloaded_error"), ok(ANSWER))
    assert run(client_for(api).complete(request_)).text == ANSWER


def test_a_timeout_is_retried_once_then_reported(request_):
    timeout = httpx.ReadTimeout("read timed out")
    api = FakeApi(timeout, timeout)
    with pytest.raises(LlmError, match="timed out"):
        run(client_for(api, timeout_seconds=5).complete(request_))
    assert len(api.requests) == 2


def test_no_connection_is_reported(request_):
    refused = httpx.ConnectError("connection refused")
    with pytest.raises(LlmError, match="could not connect"):
        run(client_for(FakeApi(refused, refused)).complete(request_))


# ------------------------------------------------------------------ choosing the client
def test_none_is_the_default_and_has_no_client():
    setup = build_llm(Settings(_env_file=None))
    assert setup.provider == "none" and setup.client is None


def test_fake_needs_no_key_and_no_network():
    setup = build_llm(Settings(_env_file=None, llm_provider="fake", llm_fake_script="disagree"))
    assert isinstance(setup.client, FakeLlmClient)
    assert setup.model == "fake/disagree"


def test_anthropic_without_a_key_is_skipped_not_a_crash():
    setup = build_llm(Settings(_env_file=None, llm_provider="anthropic", anthropic_api_key=None))
    assert setup.client is None
    assert setup.unavailable == "ANTHROPIC_API_KEY is not set"


def test_anthropic_with_a_key_builds_the_client_without_calling_anything():
    api = FakeApi()
    settings = Settings(_env_file=None, llm_provider="anthropic", anthropic_api_key=API_KEY,
                        llm_model="claude-sonnet-5-5", llm_effort="low", llm_max_calls_per_hour=3)
    setup = build_llm(settings, http_client=anthropic.DefaultAsyncHttpxClient(
        transport=httpx.MockTransport(api)))
    assert isinstance(setup.client, AnthropicLlmClient)
    assert (setup.client.model, setup.client.effort) == ("claude-sonnet-5-5", "low")
    assert setup.budget.max_per_hour == 3
    assert api.requests == []
    run(setup.aclose())


def test_the_key_is_never_shown_in_the_settings():
    settings = Settings(_env_file=None, anthropic_api_key=API_KEY)
    assert API_KEY not in repr(settings) and API_KEY not in str(settings.model_dump())


def test_an_unknown_fake_script_is_refused():
    with pytest.raises(ValueError, match="unknown fake script"):
        FakeLlmClient("nonsense")
