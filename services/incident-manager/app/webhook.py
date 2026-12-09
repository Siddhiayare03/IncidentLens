"""POST /webhooks/alertmanager: where Alertmanager sends alert notifications.

Alertmanager is configured (deploy/monitoring/kube-prometheus-stack-values.yaml) to send
"Authorization: Bearer <token>"; the token must equal the WEBHOOK_TOKEN setting.
The processing itself is in app/alert_ingest.py.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import alert_ingest
from app.auth import require_webhook_token
from app.config import Settings, get_settings
from app.db import get_session
from app.models import AlertmanagerWebhook, WebhookResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/alertmanager", response_model=WebhookResponse,
             dependencies=[Depends(require_webhook_token)],
             responses={401: {"description": "Missing or invalid token"},
                        503: {"description": "Database unavailable: Alertmanager retries"}})
def alertmanager_webhook(
    payload: AlertmanagerWebhook,
    session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> WebhookResponse:
    if payload.truncated_alerts:
        logger.warning("Alertmanager left out %d alerts from this notification (max_alerts)",
                       payload.truncated_alerts)
    results = alert_ingest.ingest(session, payload, settings)
    return WebhookResponse(processed=len(results), results=results)
