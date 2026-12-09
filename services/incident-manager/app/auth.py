"""Bearer-token checks for the endpoints that other programs call.

- POST /webhooks/alertmanager:        Alertmanager, token WEBHOOK_TOKEN.
- POST /incidents/{id}/rca:             the investigator, token RCA_TOKEN.
- remediation claim / result:           the remediator, token REMEDIATOR_TOKEN (C4).
- remediation approve / reject:         a person, token APPROVAL_TOKEN (C4).
- proposing a remediation:              either of the last two (auto or manual proposal).

Separate tokens: each caller can only do its own job, and one can be rotated without
touching the others (least privilege). The remediator never has the approval token, so it
cannot approve what it proposed.
"""

import logging
import secrets
from typing import Annotated, Literal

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


Proposer = Literal["remediator", "person"]


def _remediation_tokens(settings: Settings) -> tuple[str, str]:
    """Both remediation tokens, or 503: remediation is switched off until both Secrets exist.

    The same value for both would let the remediator approve its own proposals: refused too.
    """
    remediator, approval = settings.remediator_token, settings.approval_token
    if (remediator is None or approval is None
            or secrets.compare_digest(remediator.get_secret_value(), approval.get_secret_value())):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Remediation is not configured (REMEDIATOR_TOKEN and "
                                   "APPROVAL_TOKEN must both be set, and differ)")
    return remediator.get_secret_value(), approval.get_secret_value()


def require_remediator_token(credentials: Credentials, settings: SettingsDep) -> None:
    remediator, _ = _remediation_tokens(settings)
    check_bearer(credentials, remediator, "remediator")


def require_approval_token(credentials: Credentials, settings: SettingsDep) -> None:
    _, approval = _remediation_tokens(settings)
    check_bearer(credentials, approval, "approval")


def require_proposer(credentials: Credentials, settings: SettingsDep) -> Proposer:
    """A proposal comes from the remediator (from an RCA) or from a person (by hand)."""
    remediator, approval = _remediation_tokens(settings)
    if credentials is not None:
        given = credentials.credentials.encode()
        if secrets.compare_digest(given, remediator.encode()):
            return "remediator"
        if secrets.compare_digest(given, approval.encode()):
            return "person"
    check_bearer(None, "", "proposal")   # raises the usual 401
    raise AssertionError("unreachable")
