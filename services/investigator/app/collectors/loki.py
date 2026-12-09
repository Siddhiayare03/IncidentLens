"""Logs from Loki: the error and warning lines the service wrote during the window.

Raw logs are long and repetitive, so the lines are grouped by *template* (the message with
IDs and numbers replaced): "connection timeout expired (312 lines)" instead of 312 lines.

Kept:    ERROR / CRITICAL lines, WARNING lines from the application (e.g. the chaos switches'
         "CHAOS EXPERIMENT ACTIVE"), and non-JSON lines mentioning error/fatal/panic
         (PostgreSQL writes plain text).
Dropped: the access log's 4xx WARNING lines and the routes' "... not found" warnings:
         a 404 is the client's mistake (docs/slo.md), and the traffic generator asks for a
         missing order on purpose.

Errors and warnings are two separate queries, so hundreds of warnings can never push the
errors out of Loki's line limit.
"""

import json
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from app.collectors.base import DEPENDENCIES, CollectContext, message_template
from app.evidence import EvidenceDraft

ERROR_WORDS = "(?i)(error|fatal|panic|exception|traceback|critical)"
WARNING_WORDS = "(?i)warn"
MAX_ERROR_LINES = 1000   # Loki returns at most this many lines per query
MAX_WARNING_LINES = 300
TOP_TEMPLATES = 5     # how many message groups the evidence keeps
# logfmt level names (e.g. the postgres exporter writes "level=WARN").
LEVEL_NAMES = {"WARN": "WARNING"}


def logql_errors(service: str, namespace: str) -> str:
    return f'{{namespace="{namespace}", app="{service}"}} |~ "{ERROR_WORDS}"'


def logql_warnings(service: str, namespace: str) -> str:
    """Warning lines that are not also error lines (those are in the first query)."""
    return f'{{namespace="{namespace}", app="{service}"}} |~ "{WARNING_WORDS}" !~ "{ERROR_WORDS}"'


def classify_line(line: str) -> tuple[str, str] | None:
    """Return (level, message) for a line worth keeping, or None to drop it."""
    try:
        entry: dict[str, Any] = json.loads(line)
    except ValueError:
        entry = {}
    if not isinstance(entry, dict) or "level" not in entry:
        # Plain text. A stated level wins ("level=warn ... Error loading config" is a warning);
        # otherwise the worst word in the line (PostgreSQL: "FATAL:  remaining connection slots...").
        stated = re.search(r"(?i)\blevel=(\w+)", line)
        if stated:
            level = stated.group(1).upper()
            level = LEVEL_NAMES.get(level, level)
            return (level, line) if level in ("WARNING", "ERROR", "CRITICAL", "FATAL", "PANIC") else None
        upper = line.upper()
        level = next((lv for lv in ("PANIC", "FATAL", "ERROR", "WARNING") if lv in upper), "ERROR")
        return level, line
    level = str(entry.get("level", "")).upper()
    if level not in ("WARNING", "ERROR", "CRITICAL"):
        return None
    status = entry.get("status")
    if entry.get("logger") == "app.access" and isinstance(status, int) and status < 500:
        return None  # 4xx: the client's mistake, not the service's
    message = str(entry.get("message", line))
    if level == "WARNING" and entry.get("logger") == "app.routes" and message.endswith("not found"):
        return None  # "Order <id> not found": answered with a 404, the client's mistake
    if entry.get("exception"):
        # The last line of a traceback names the actual error.
        message += " | " + str(entry["exception"]).strip().splitlines()[-1]
    return level, message


def _evidence(service: str, query: str, lines: list[tuple[int, str]], truncated: bool) -> EvidenceDraft:
    kept = [(ts, parsed) for ts, line in lines if (parsed := classify_line(line))]
    if not kept:
        return EvidenceDraft(
            source="loki", kind="logs.errors", title=f"{service}: error and warning logs",
            summary=f"{service} wrote no error or warning lines in the window.",
            signal="normal", query=query, data={"lines": 0},
        )

    levels = Counter(level for _, (level, _) in kept)
    groups: dict[str, dict[str, Any]] = {}
    for ts, (level, message) in kept:
        template = message_template(message)
        group = groups.setdefault(template, {
            "template": template, "level": level, "count": 0,
            "example": message[:500], "first_seen": ts, "last_seen": ts,
        })
        group["count"] += 1
        group["first_seen"] = min(group["first_seen"], ts)
        group["last_seen"] = max(group["last_seen"], ts)
    top = sorted(groups.values(), key=lambda g: g["count"], reverse=True)[:TOP_TEMPLATES]
    for group in top:
        for key in ("first_seen", "last_seen"):
            group[key] = datetime.fromtimestamp(group[key] / 1e9, tz=timezone.utc).isoformat()

    total = f"at least {len(kept)}" if truncated else str(len(kept))
    level_text = ", ".join(f"{count} {level}" for level, count in levels.most_common())
    first = top[0]
    return EvidenceDraft(
        source="loki", kind="logs.errors", title=f"{service}: error and warning logs",
        summary=(
            f"{service} wrote {total} error/warning lines ({level_text}). "
            f"Most common: \"{first['template']}\" ({first['count']}x)."
        ),
        # Warnings alone (e.g. an active chaos switch) are worth a look but aren't failures.
        signal="abnormal" if levels.keys() & {"ERROR", "CRITICAL", "FATAL", "PANIC"} else "info",
        query=query,
        data={
            "lines": len(kept), "truncated": truncated,
            "levels": dict(levels), "distinct_messages": len(groups), "top": top,
        },
    )


async def _query(ctx: CollectContext, query: str, limit: int) -> tuple[list[tuple[int, str]], bool]:
    """The matching lines (newest first) and whether Loki's limit cut them off."""
    response = await ctx.http.get(
        f"{ctx.settings.loki_url}/loki/api/v1/query_range",
        params={
            "query": query,
            "start": int(ctx.window.start.timestamp() * 1e9),
            "end": int(ctx.window.end.timestamp() * 1e9),
            "limit": limit,
            "direction": "backward",
        },
    )
    response.raise_for_status()
    streams = response.json()["data"]["result"]
    lines = [(int(ts), line) for stream in streams for ts, line in stream["values"]]
    return lines, len(lines) >= limit


async def collect(ctx: CollectContext) -> list[EvidenceDraft]:
    drafts = []
    for service in [ctx.service, *DEPENDENCIES.get(ctx.service, [])]:
        errors_query = logql_errors(service, ctx.namespace)
        warnings_query = logql_warnings(service, ctx.namespace)
        errors, errors_cut = await _query(ctx, errors_query, MAX_ERROR_LINES)
        warnings, warnings_cut = await _query(ctx, warnings_query, MAX_WARNING_LINES)
        drafts.append(_evidence(service, "\n".join((errors_query, warnings_query)), errors + warnings,
                                truncated=errors_cut or warnings_cut))
    return drafts
