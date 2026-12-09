"""Runs every collector for one incident and builds the evidence bundle.

  1. Read the incident (incident-manager). Without it there is nothing to investigate.
  2. Work out the time window.
  3. Run the collectors AT THE SAME TIME (asyncio.gather): the slowest source sets the pace.
  4. A collector that fails becomes a CollectorError in the bundle (and a log line and a
     metric), never a crash: the evidence from the other sources is still useful, and the
     report must say which source was missing.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from uuid import UUID

import httpx2 as httpx

from app.collectors import kubernetes, loki, prometheus, tempo
from app.collectors.base import CollectContext, parse_time
from app.collectors.incident import describe_incident, fetch_incident, investigation_window
from app.config import Settings
from app.evidence import CollectorError, EvidenceBundle, EvidenceDraft
from app.metrics import COLLECTOR_DURATION, COLLECTOR_ERRORS, EVIDENCE_ITEMS

logger = logging.getLogger(__name__)

Collector = Callable[[CollectContext], Awaitable[list[EvidenceDraft]]]

# Order here = order of the evidence IDs (E1, E2, ...): what's wrong first, then the details.
COLLECTORS: dict[str, Collector] = {
    "kubernetes": kubernetes.collect,
    "prometheus": prometheus.collect,
    "loki": loki.collect,
    "tempo": tempo.collect,
}


async def _run(name: str, collector: Collector, ctx: CollectContext) -> list[EvidenceDraft] | CollectorError:
    start = time.perf_counter()
    try:
        drafts = await collector(ctx)
    except Exception as exc:  # any failure of one source is reported, not raised
        COLLECTOR_ERRORS.labels(name).inc()
        logger.warning("Collector %s failed: %s", name, exc, exc_info=True,
                       extra={"collector": name, "incident_id": ctx.incident["id"]})
        return CollectorError(collector=name, message=f"{type(exc).__name__}: {exc}"[:500])
    finally:
        COLLECTOR_DURATION.labels(name).observe(time.perf_counter() - start)
    for draft in drafts:
        EVIDENCE_ITEMS.labels(name, draft.signal).inc()
    return drafts


async def collect_evidence(
    incident_id: UUID,
    settings: Settings,
    http: httpx.AsyncClient,
    kube: httpx.AsyncClient,
    now: datetime | None = None,
) -> EvidenceBundle:
    """Collect all evidence for one incident. Raises IncidentNotFound for an unknown ID."""
    incident = await fetch_incident(http, settings, incident_id)
    return await collect_for_incident(incident, settings, http, kube, now)


async def collect_for_incident(
    incident: dict,
    settings: Settings,
    http: httpx.AsyncClient,
    kube: httpx.AsyncClient,
    now: datetime | None = None,
) -> EvidenceBundle:
    """Collect all evidence for an incident already read from incident-manager."""
    now = now or datetime.now(timezone.utc)
    incident_id = UUID(incident["id"])
    window = investigation_window(incident, settings, now)
    ctx = CollectContext(
        incident=incident,
        service=incident["service"],
        namespace=settings.target_namespace,
        window=window,
        incident_started=parse_time(incident["started_at"]),
        settings=settings,
        http=http,
        kube=kube,
    )

    results = await asyncio.gather(*(_run(name, fn, ctx) for name, fn in COLLECTORS.items()))
    drafts: list[EvidenceDraft] = [describe_incident(incident, settings)]
    errors: list[CollectorError] = []
    for result in results:
        if isinstance(result, CollectorError):
            errors.append(result)
        else:
            drafts.extend(result)

    bundle = EvidenceBundle.build(
        incident_id=incident_id, service=ctx.service, window=window,
        collected_at=now, drafts=drafts, errors=errors,
    )
    logger.info(
        "Collected %d evidence items for incident %s (%d abnormal, %d collector errors)",
        len(bundle.evidence), incident_id,
        sum(e.signal == "abnormal" for e in bundle.evidence), len(errors),
        extra={"incident_id": str(incident_id), "service": ctx.service},
    )
    return bundle
