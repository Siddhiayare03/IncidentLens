"""A fake world for the tests: incident-manager, Prometheus, Loki, Tempo and the Kubernetes API.

The scenario: payments has a memory leak. It was OOM-killed at 10:05 and the incident
started at 10:06. A new version (with CHAOS_MEMORY_LEAK_MB_PER_MIN added) rolled out at 09:55.
"""

import copy
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx2 as httpx

INCIDENT_ID = "11111111-2222-3333-4444-555555555555"
STARTED = datetime(2026, 12, 9, 10, 6, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 9, 10, 20, tzinfo=timezone.utc)
RCA_TOKEN = "test-rca-token-0123456789"


def ts(hour: int, minute: int) -> float:
    return datetime(2026, 12, 9, hour, minute, tzinfo=timezone.utc).timestamp()


def iso(hour: int, minute: int) -> str:
    return datetime(2026, 12, 9, hour, minute, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def incident(**overrides: Any) -> dict[str, Any]:
    data = {
        "id": INCIDENT_ID, "title": "payments: container was OOMKilled", "service": "payments",
        "severity": "sev2", "status": "open", "started_at": STARTED.isoformat(), "resolved_at": None,
        "alerts": [{
            "alertname": "IncidentLensOOMKilled", "status": "firing", "category": "degraded",
            "starts_at": STARTED.isoformat(), "ends_at": None,
            "annotations": {"summary": "payments was OOMKilled"},
        }],
        "events": [],
    }
    data.update(overrides)
    return data


def series(*points: tuple[float, float]) -> dict[str, Any]:
    return {"metric": {}, "values": [[t, str(v)] for t, v in points]}


# Prometheus answers by a piece of the query. Anything else: no data.
PROMETHEUS = {
    "container_memory_working_set_bytes": series((ts(9, 40), 0.40), (ts(9, 50), 0.42), (ts(10, 7), 0.99), (ts(10, 15), 0.45)),
    "kube_pod_container_status_restarts_total": series((ts(9, 50), 0), (ts(10, 6), 1), (ts(10, 15), 0)),
    'status=~"5.."': series((ts(9, 50), 0.0), (ts(10, 10), 0.0)),
    "http_request_duration_seconds_bucket": series((ts(9, 50), 0.005), (ts(10, 10), 0.006)),
    "rate(http_requests_total": series((ts(9, 50), 0.3), (ts(10, 10), 0.3)),
}


def kube_pod(name: str = "payments-7d9f-abcde") -> dict[str, Any]:
    return {
        "metadata": {"name": name, "creationTimestamp": iso(9, 55)},
        "status": {
            "phase": "Running",
            "containerStatuses": [{
                "name": "payments", "image": "ghcr.io/x/payments:sha-1", "ready": True, "restartCount": 1,
                "state": {"running": {"startedAt": iso(10, 5)}},
                "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": iso(10, 5)}},
            }],
        },
    }


def replicaset(revision: int, created: str, env: list[dict[str, Any]], image: str = "ghcr.io/x/payments:sha-1") -> dict[str, Any]:
    return {
        "metadata": {"name": f"payments-rs{revision}", "creationTimestamp": created,
                     "annotations": {"deployment.kubernetes.io/revision": str(revision)}},
        "spec": {"template": {"spec": {"containers": [{"name": "payments", "image": image, "env": env}]}}},
        "status": {"replicas": 1 if revision == 2 else 0, "readyReplicas": 1 if revision == 2 else 0},
    }


KUBE = {
    "/apis/apps/v1/namespaces/incidentlens/deployments/payments": {
        "metadata": {"name": "payments"},
        "spec": {"replicas": 1, "template": {"spec": {"containers": [{"image": "ghcr.io/x/payments:sha-1"}]}}},
        "status": {"replicas": 1, "readyReplicas": 1, "updatedReplicas": 1,
                   "conditions": [{"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}]},
    },
    "/api/v1/namespaces/incidentlens/pods": {"items": [kube_pod()]},
    "/api/v1/namespaces/incidentlens/events": {"items": [
        {"type": "Warning", "reason": "BackOff", "message": "Back-off restarting failed container payments",
         "involvedObject": {"kind": "Pod", "name": "payments-7d9f-abcde"}, "lastTimestamp": iso(10, 5), "count": 2},
        {"type": "Warning", "reason": "BackOff", "message": "Back-off pulling image",
         "involvedObject": {"kind": "Pod", "name": "orders-1-x"}, "lastTimestamp": iso(10, 5)},
        {"type": "Normal", "reason": "Pulled", "message": "old event",
         "involvedObject": {"kind": "Pod", "name": "payments-7d9f-abcde"}, "lastTimestamp": iso(8, 0)},
    ]},
    "/apis/apps/v1/namespaces/incidentlens/replicasets": {"items": [
        replicaset(1, iso(8, 0), [{"name": "LOG_LEVEL", "value": "INFO"}, {"name": "DB_PASSWORD", "value": "old"}]),
        replicaset(2, iso(9, 55), [{"name": "LOG_LEVEL", "value": "INFO"}, {"name": "DB_PASSWORD", "value": "new"},
                                   {"name": "CHAOS_MEMORY_LEAK_MB_PER_MIN", "value": "30"}]),
    ]},
}

LOKI_LINES = [
    json.dumps({"level": "WARNING", "logger": "app.chaos", "message": "CHAOS EXPERIMENT ACTIVE: memory leak 30 MB/min"}),
    json.dumps({"level": "WARNING", "logger": "app.access", "message": "GET /payments/x 404", "status": 404}),
    json.dumps({"level": "ERROR", "logger": "app.access", "message": "POST /payments 500 3.1ms", "status": 500}),
    json.dumps({"level": "ERROR", "logger": "app.access", "message": "POST /payments 500 4.7ms", "status": 500}),
]

TEMPO = {"traces": [
    {"traceID": "abc", "rootTraceName": "POST /payments", "durationMs": 900, "startTimeUnixNano": str(int(ts(10, 6) * 1e9))},
    {"traceID": "def", "rootTraceName": "GET /payments", "durationMs": 1200, "startTimeUnixNano": str(int(ts(10, 7) * 1e9))},
]}


class FakeWorld:
    """Routes each request to the matching fake answer. Set `broken` to make a source fail."""

    def __init__(self) -> None:
        # Deep copies: a test may change nested answers without affecting the next test.
        self.incident = incident()
        self.prometheus = copy.deepcopy(PROMETHEUS)
        self.kube = copy.deepcopy(KUBE)
        self.loki_lines = list(LOKI_LINES)
        self.tempo = copy.deepcopy(TEMPO)
        self.broken: set[str] = set()
        self.requests: list[httpx.Request] = []
        # incident-manager's side of POST /incidents/{id}/rca
        self.rca_token = RCA_TOKEN
        self.stored_reports: list[dict[str, Any]] = []
        self.rca_store_status = 201       # set e.g. 503 to make storing fail
        # 5.4: GET /incidents (the list the loop reads) and GET /incidents/{id}/rca
        self.incident_list: list[dict[str, Any]] = [
            {**self.incident, "source": "alertmanager", "created_at": STARTED.isoformat()}]
        self.list_status = 200
        self.rca_lookup_status = 200      # set e.g. 500: "can't tell if a report exists"
        self.has_manual_rca = False       # a report stored earlier, e.g. by hand
        # 5.4: Discord's webhook endpoint
        self.discord_messages: list[dict[str, Any]] = []
        self.discord_status = 204
        self.discord_error: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = urlparse(str(request.url))
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        host = url.hostname or ""
        for name in self.broken:
            if name in host or (name == "kubernetes" and host == "kube"):
                return httpx.Response(503, text=f"{name} is down")

        if host == "discord.com":
            self.discord_messages.append(json.loads(request.content))
            if self.discord_error is not None:
                raise self.discord_error
            return httpx.Response(self.discord_status)
        if "incident-manager" in host:
            if request.method == "POST" and url.path == f"/incidents/{self.incident['id']}/rca":
                if self.rca_store_status != 201:
                    return httpx.Response(self.rca_store_status, json={"detail": "refused"})
                if request.headers.get("authorization") != f"Bearer {self.rca_token}":
                    return httpx.Response(401, json={"detail": "Missing or invalid bearer token"})
                self.stored_reports.append(json.loads(request.content))
                return httpx.Response(201, json={"id": len(self.stored_reports)})
            if request.method == "GET" and url.path == "/incidents":
                # GET /incidents?status=...&source=... (the 5.4 loop)
                if self.list_status != 200:
                    return httpx.Response(self.list_status, text="down")
                items = [i for i in self.incident_list
                         if i["status"] == params.get("status") and i["source"] == params.get("source")]
                return httpx.Response(200, json={"items": items, "total": len(items), "limit": 200, "offset": 0})
            if request.method == "GET" and url.path == f"/incidents/{self.incident['id']}/rca":
                if self.rca_lookup_status != 200:
                    return httpx.Response(self.rca_lookup_status, text="error")
                if self.stored_reports or self.has_manual_rca:
                    return httpx.Response(200, json={"method": "rules-v1"})
                return httpx.Response(404, json={"detail": "not investigated yet"})
            if url.path == f"/incidents/{self.incident['id']}":
                return httpx.Response(200, json=self.incident)
            return httpx.Response(404, json={"detail": "not found"})
        if "prometheus" in host:
            query = params.get("query", "")
            # In PROMETHEUS order: the error-ratio query also contains "rate(http_requests_total",
            # so its more specific key comes first.
            for key in self.prometheus:
                if key in query:
                    return httpx.Response(200, json={"status": "success",
                                                     "data": {"resultType": "matrix", "result": [self.prometheus[key]]}})
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": []}})
        if "loki" in host:
            query = params.get("query", "")
            app_name = "postgres" if 'app="postgres"' in query else "payments"
            lines = self.loki_lines if app_name == "payments" else []
            # Filter like Loki would: |~ keeps matching lines, !~ drops them.
            for op, pattern in re.findall(r'(\|~|!~) "([^"]+)"', query):
                keep = op == "|~"
                lines = [line for line in lines if bool(re.search(pattern, line)) == keep]
            values = [[str(int(ts(10, 6) * 1e9) + i), line] for i, line in enumerate(lines)]
            return httpx.Response(200, json={"status": "success", "data": {"result": [{"stream": {}, "values": values}] if values else []}})
        if "tempo" in host:
            return httpx.Response(200, json=self.tempo)
        if host == "kube":
            body = self.kube.get(url.path)
            return httpx.Response(200, json=body) if body is not None else httpx.Response(404, json={"kind": "Status"})
        return httpx.Response(500, text=f"unexpected request {request.url}")

    def clients(self) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
        transport = httpx.MockTransport(self.handler)
        return (httpx.AsyncClient(transport=transport),
                httpx.AsyncClient(transport=transport, base_url="http://kube"))


# ------------------------------------------------------------------ AI second opinion (5.3)
FIXTURES = Path(__file__).parent / "fixtures" / "llm"


class StaticLlmClient:
    """Returns the same text every time (a fixture), or raises `error`. No network."""

    provider = "fake"

    def __init__(self, text: str = "", error: Exception | None = None) -> None:
        self.model = "static"
        self.text = text
        self.error = error
        self.requests: list[Any] = []

    async def complete(self, request):
        from app.llm.client import LlmReply
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return LlmReply(text=self.text, model=self.model, input_tokens=100, output_tokens=50,
                        tokens_estimated=True, cost_usd=0.0)

    async def aclose(self) -> None:
        return None


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def llm_setup(client=None, *, provider: str = "fake", calls_per_hour: int = 10,
              max_prompt_chars: int = 200_000, unavailable: str | None = None):
    """An LlmSetup around any client (FakeLlmClient, StaticLlmClient...)."""
    from app.llm.budget import CallBudget
    from app.llm.client import LlmSetup
    return LlmSetup(provider=provider, model=getattr(client, "model", None), client=client,
                    budget=CallBudget(calls_per_hour), max_prompt_chars=max_prompt_chars,
                    unavailable=unavailable)
