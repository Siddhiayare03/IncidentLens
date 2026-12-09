"""Bearer-token checks for the endpoints that other programs call.

- POST /webhooks/alertmanager: Alertmanager, token WEBHOOK_TOKEN.
- POST /incidents/{id}/rca:      the investigator, token RCA_TOKEN.

Two separate tokens: each caller can only do its own job, and one can be rotated
without touching the other (least privilege).
"""

import logging
import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# auto_error=False: we answer 401 ourselves, with the same message for every failure.
bearer = HTTPBearer(auto_error=False)

Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def check_bearer(credentials: HTTPAuthorizationCredentials | None, expected: str, caller: str) -> None:
    # compare_digest takes the same time whether the first or the last character differs,
    # so an attacker can't guess the token one character at a time by measuring response times.
    if credentials is None or not secrets.compare_digest(credentials.credentials.encode(),
                                                         expected.encode()):
        logger.warning("Rejected %s call: missing or wrong token", caller)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Missing or invalid bearer token",
                            headers={"WWW-Authenticate": "Bearer"})


def require_webhook_token(credentials: Credentials, settings: SettingsDep) -> None:
    check_bearer(credentials, settings.webhook_token.get_secret_value(), "webhook")


def require_rca_token(credentials: Credentials, settings: SettingsDep) -> None:
    check_bearer(credentials, settings.rca_token.get_secret_value(), "RCA")
