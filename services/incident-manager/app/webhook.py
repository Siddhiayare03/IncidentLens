"""POST /webhooks/alertmanager: where Alertmanager sends alert notifications.

Alertmanager is configured (deploy/monitoring/kube-prometheus-stack-values.yaml) to send
"Authorization: Bearer <token>"; the token must equal the WEBHOOK_TOKEN setting.
The processing itself is in app/alert_ingest.py.
"""

import logging
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app import alert_ingest
from app.config import Settings, get_settings
from app.db import get_session
from app.models import AlertmanagerWebhook, WebhookResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# auto_error=False: we answer 401 ourselves, with the same message for every failure.
bearer = HTTPBearer(auto_error=False)


def require_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    expected = settings.webhook_token.get_secret_value()
    # compare_digest takes the same time whether the first or the last character differs,
    # so an attacker can't guess the token one character at a time by measuring response times.
    if credentials is None or not secrets.compare_digest(credentials.credentials.encode(),
                                                         expected.encode()):
        logger.warning("Rejected webhook call: missing or wrong token")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Missing or invalid bearer token",
                            headers={"WWW-Authenticate": "Bearer"})


@router.post("/alertmanager", response_model=WebhookResponse,
             dependencies=[Depends(require_token)],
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
