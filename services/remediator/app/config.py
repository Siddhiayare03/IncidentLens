"""Remediator configuration, read from environment variables (or a local .env file).

What the remediator may do is NOT configuration: the allowlist is code (app/actions.py), the
Kubernetes permissions are its Role (deploy/helm/values/remediator.yaml). Settings only choose
how often it looks, where things are, and whether it acts or only reports (REMEDIATION_MODE).
"""

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Where Kubernetes mounts the pod's ServiceAccount token and the cluster's CA certificate.
SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
DISCORD_WEBHOOK_PREFIXES = ("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")
# An Argo CD API token is a JWT: three base64url parts joined by dots, nothing else.
ARGOCD_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    service_name: str = "remediator"
    service_version: str = "0.2.2"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["text", "json"] = "text"
    tracing_enabled: bool = False

    # ---- what it acts on ----
    incident_manager_url: str = "http://incident-manager:8004"
    # In the pod: the API server, with the ServiceAccount token. On a PC: `kubectl proxy`.
    kubernetes_api_url: str = "https://kubernetes.default.svc"
    target_namespace: str = "incidentlens"
    argocd_namespace: str = "argocd"
    http_timeout_seconds: float = Field(default=10.0, gt=0, le=60)

    # ---- the remediator's token for incident-manager (propose, claim, report) ----
    # From the hand-made Secret `remediator-token`. Not set: the loop does not start.
    # It can NOT approve: approving needs a different token that only a person uses.
    remediator_token: SecretStr | None = Field(default=None, min_length=16)

    # ---- the Argo CD API, for sync_app (C4b) ----
    # In-cluster address of argocd-server. The token belongs to the Argo CD account
    # `remediator`, which may ONLY sync incidentlens/orders, payments and inventory. From the
    # hand-made Secret `remediator-argocd-token`. Not set: sync_app is refused in execute mode.
    argocd_url: str = "http://argocd-server.argocd.svc"
    argocd_token: SecretStr | None = Field(default=None, min_length=16)

    # ---- dry-run or execute ----
    # dry-run: approved remediations are claimed and pre-checked, and the report says what
    #          WOULD have been done; nothing in the cluster changes. The C4a setting.
    # execute: the action is carried out (C4b-2, approved separately; CI refuses it in Git).
    remediation_mode: Literal["dry-run", "execute"] = "dry-run"

    # ---- the loop ----
    poll_seconds: float = Field(default=15, ge=5, le=600)
    # Propose fixes for new RCA reports (the allowlist mapping in app/actions.py). A person
    # still approves each one. False: only proposals made by hand are handled.
    auto_propose: bool = True
    # Incidents older than this get no automatic proposal (an old RCA describes an old state).
    propose_max_age_minutes: int = Field(default=120, ge=5, le=1440)

    # ---- safety limits ----
    # At most one action per target in this many minutes (a restart loop helps nobody).
    target_cooldown_minutes: int = Field(default=10, ge=0, le=240)
    # At most this many actions (any target) in a rolling hour.
    max_actions_per_hour: int = Field(default=5, ge=1, le=50)

    # ---- recovery check ----
    verify_timeout_seconds: float = Field(default=300, ge=30, le=1800)
    verify_poll_seconds: float = Field(default=5, ge=1, le=60)

    # ---- Discord: proposals and outcomes (the investigator's channel and Secret) ----
    discord_webhook_url: SecretStr | None = None

    @field_validator("discord_webhook_url", "remediator_token", "argocd_token", mode="before")
    @classmethod
    def _empty_means_unset(cls, value):
        return None if value in ("", None) else value

    _discord_url_rejected: bool = PrivateAttr(default=False)
    _argocd_token_rejected: bool = PrivateAttr(default=False)

    @model_validator(mode="after")
    def _only_discord_webhooks(self) -> "Settings":
        # Not an error on purpose: pydantic's message would repeat the (secret) URL in the log.
        url = self.discord_webhook_url
        if url is not None and not url.get_secret_value().startswith(DISCORD_WEBHOOK_PREFIXES):
            self.discord_webhook_url = None
            self._discord_url_rejected = True
        # Same reasoning: a wrong Secret (e.g. pasted text that is not a token) is dropped
        # with a warning that never repeats the value, and /actions shows it.
        token = self.argocd_token
        if token is not None and not ARGOCD_TOKEN_SHAPE.fullmatch(token.get_secret_value()):
            self.argocd_token = None
            self._argocd_token_rejected = True
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
