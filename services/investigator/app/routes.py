"""HTTP endpoints of the investigator.

- POST /investigations/evidence (5.1): collect the evidence for an incident and return it.
- POST /investigations (5.2): investigate (app/graph.py), store the RCA report in
  incident-manager, return it. Since 5.3 the report may carry an AI second opinion.

Read-only towards the cluster. The one thing written anywhere is the report, to incident-manager.
"""

import logging
import time
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

import httpx2 as httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.collect import collect_evidence
from app.collectors.incident import IncidentNotFound
from app.config import Settings, get_settings
from app.evidence import EvidenceBundle, InvestigationRequest
from app.graph import investigate
from app.llm.client import LlmSetup
from app.metrics import INVESTIGATION_DURATION, INVESTIGATIONS, REPORT_STORE_FAILURES
from app.report import InvestigationResult, RcaReport

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/investigations", tags=["investigations"])


@dataclass(frozen=True)
class Clients:
    http: httpx.AsyncClient   # Prometheus, Loki, Tempo, incident-manager
    kube: httpx.AsyncClient   # Kubernetes API


def get_clients(request: Request) -> Clients:
    """The HTTP clients created at start-up (app/main.py). Tests replace this."""
    return request.app.state.clients


def get_llm(request: Request) -> LlmSetup:
    """The AI set-up created at start-up (app/main.py, LLM_PROVIDER). Tests replace this."""
    return request.app.state.llm


@router.post("/evidence", response_model=EvidenceBundle)
async def evidence(
    body: InvestigationRequest,
    clients: Annotated[Clients, Depends(get_clients)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> EvidenceBundle:
    """Collect the evidence for one incident (read-only).

    404 if incident-manager has no such incident; 502 if incident-manager can't be reached.
    A data source that fails does NOT fail the request: it is listed under `errors`.
    """
    try:
        return await collect_evidence(body.incident_id, settings, clients.http, clients.kube)
    except IncidentNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Incident {body.incident_id} not found")
    except httpx.HTTPError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"incident-manager could not be read: {exc}") from exc


async def store_report(rca: RcaReport, settings: Settings, http: httpx.AsyncClient) -> str | None:
    """POST the report to incident-manager. Returns None if stored, else why it wasn't.

    A failure here doesn't fail the investigation: the caller still gets the report.
    """
    if settings.rca_token is None:
        return "RCA_TOKEN is not set: the report was not stored"
    try:
        response = await http.post(
            f"{settings.incident_manager_url}/incidents/{rca.incident_id}/rca",
            json=rca.stored_summary(),
            headers={"Authorization": f"Bearer {settings.rca_token.get_secret_value()}"},
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        REPORT_STORE_FAILURES.inc()
        logger.warning("Could not store the RCA report for incident %s: %s", rca.incident_id, exc,
                       extra={"incident_id": str(rca.incident_id)})
        return f"incident-manager did not accept the report: {exc}"[:500]
    return None


@router.post("", response_model=InvestigationResult)
async def run_investigation(
    body: InvestigationRequest,
    clients: Annotated[Clients, Depends(get_clients)],
    settings: Annotated[Settings, Depends(get_settings)],
    llm: Annotated[LlmSetup, Depends(get_llm)],
) -> InvestigationResult:
    """Investigate one incident: evidence, rule-based hypotheses, a structured RCA report.

    The report is stored in incident-manager (GET /incidents/{id}/rca) when RCA_TOKEN is set;
    `stored` says whether that worked. 404 / 502 as for /investigations/evidence.
    With LLM_PROVIDER set, `llm` holds the AI second opinion and `agreement` how it compares;
    the conclusion is always the rules'.
    """
    try:
        return await investigate_and_store(body.incident_id, settings, clients, llm, trigger="manual")
    except IncidentNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Incident {body.incident_id} not found")
    except httpx.HTTPError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"incident-manager could not be read: {exc}") from exc


async def investigate_and_store(incident_id: UUID, settings: Settings, clients: Clients,
                                llm: LlmSetup, *, trigger: Literal["manual", "auto"]) -> InvestigationResult:
    """Investigate one incident and store the report. Used by the API and by the 5.4 loop,
    so both behave exactly alike. Raises IncidentNotFound / httpx.HTTPError like investigate().
    """
    start = time.perf_counter()
    rca, _steps = await investigate(incident_id, settings=settings,
                                    http=clients.http, kube=clients.kube, llm=llm)
    rca = rca.model_copy(update={"trigger": trigger})
    INVESTIGATIONS.labels(rca.conclusion).inc()
    INVESTIGATION_DURATION.observe(time.perf_counter() - start)
    error = await store_report(rca, settings, clients.http)
    return InvestigationResult(**rca.model_dump(), stored=error is None, store_error=error)
