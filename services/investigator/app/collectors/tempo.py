"""Traces from Tempo: requests to the service that failed or were slow during the window.

A trace shows where one request spent its time (docs/tracing.md). The evidence keeps the
count and the slowest few, with their trace IDs, so a person can open them in Grafana.

TraceQL: status=error is a failed span; duration > 500ms matches the latency SLO threshold.
"""

from collections import Counter
from datetime import datetime, timezone

from app.collectors.base import CollectContext
from app.evidence import EvidenceDraft

SEARCH_LIMIT = 50
SLOW_MS = 500


def traceql(service: str) -> str:
    return f'{{ resource.service.name = "{service}" && (status = error || duration > {SLOW_MS}ms) }}'


async def collect(ctx: CollectContext) -> list[EvidenceDraft]:
    query = traceql(ctx.service)
    response = await ctx.http.get(
        f"{ctx.settings.tempo_url}/api/search",
        params={
            "q": query,
            "start": int(ctx.window.start.timestamp()),
            "end": int(ctx.window.end.timestamp()),
            "limit": SEARCH_LIMIT,
        },
    )
    response.raise_for_status()
    traces = response.json().get("traces") or []

    if not traces:
        return [EvidenceDraft(
            source="tempo", kind="traces.problems", title=f"{ctx.service}: failed or slow requests (traces)",
            summary=f"No failed or slow (> {SLOW_MS} ms) traces for {ctx.service} in the window.",
            signal="normal", query=query, data={"traces": 0},
        )]

    slowest = sorted(traces, key=lambda t: t.get("durationMs") or 0, reverse=True)[:5]
    endpoints = Counter(t.get("rootTraceName", "?") for t in traces)
    count = f"at least {len(traces)}" if len(traces) >= SEARCH_LIMIT else str(len(traces))
    top_endpoint, top_count = endpoints.most_common(1)[0]
    return [EvidenceDraft(
        source="tempo", kind="traces.problems", title=f"{ctx.service}: failed or slow requests (traces)",
        summary=(
            f"{count} failed or slow traces; most on \"{top_endpoint}\" ({top_count}). "
            f"Slowest: {slowest[0].get('durationMs', 0)} ms."
        ),
        signal="abnormal",
        query=query,
        data={
            "traces": len(traces),
            "truncated": len(traces) >= SEARCH_LIMIT,
            "by_endpoint": dict(endpoints.most_common(5)),
            "slowest": [
                {
                    "trace_id": t.get("traceID"),
                    "endpoint": t.get("rootTraceName"),
                    "duration_ms": t.get("durationMs"),
                    "start": datetime.fromtimestamp(int(t.get("startTimeUnixNano", 0)) / 1e9,
                                                    tz=timezone.utc).isoformat(),
                }
                for t in slowest
            ],
        },
    )]
