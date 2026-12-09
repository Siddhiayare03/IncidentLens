"""HTTP endpoints of the investigator.

5.1 has one: collect the evidence for an incident and return it. Nothing is stored and
nothing is changed; later milestones add the reasoning and the report on top of it.
"""

from dataclasses import dataclass
from typing import Annotated

import httpx2 as httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.collect import collect_evidence
from app.collectors.incident import IncidentNotFound
from app.config import Settings, get_settings
from app.evidence import EvidenceBundle, InvestigationRequest

router = APIRouter(prefix="/investigations", tags=["investigations"])


@dataclass(frozen=True)
class Clients:
    http: httpx.AsyncClient   # Prometheus, Loki, Tempo, incident-manager
    kube: httpx.AsyncClient   # Kubernetes API


def get_clients(request: Request) -> Clients:
    """The HTTP clients created at start-up (app/main.py). Tests replace this."""
    return request.app.state.clients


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
