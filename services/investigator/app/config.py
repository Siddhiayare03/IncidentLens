"""Investigator configuration, read from environment variables (or a local .env file).

Every address has an in-cluster default, so the Deployment only needs to set what differs.
To run on your PC, point them at port-forwards (see .env.example and docs/investigator.md).
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Where Kubernetes mounts the pod's ServiceAccount token and the cluster's CA certificate.
SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")

DISCORD_WEBHOOK_PREFIXES = ("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")


class Settings(BaseSettings):
    """Settings are validated when the service starts."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    service_name: str = "investigator"
    service_version: str = "1.0.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["text", "json"] = "text"
    tracing_enabled: bool = False

    # ---- Where the evidence comes from (all read-only) ----
    incident_manager_url: str = "http://incident-manager:8004"
    prometheus_url: str = "http://monitoring-kube-prometheus-prometheus.monitoring.svc:9090"
    loki_url: str = "http://loki.monitoring.svc:3100"
    tempo_url: str = "http://tempo.monitoring.svc:3200"
    # In the pod: the API server, with the ServiceAccount token. On your PC: `kubectl proxy`
    # (http://localhost:8001), which adds your own credentials.
    kubernetes_api_url: str = "https://kubernetes.default.svc"
    # The namespace whose services are investigated (the Role only allows this one).
    target_namespace: str = "incidentlens"

    # ---- Investigation window ----
    # Look this far back before the incident started (the cause often comes first:
    # a deploy, a slow memory climb).
    lookback_minutes: int = Field(default=30, ge=5, le=240)
    # Alerts fire minutes AFTER a problem begins (their `for:` time, scrapes, rule evaluation),
    # and an alert-opened incident starts when its first alert fired. Metrics are compared with
    # a baseline that ends this long before the incident start, so the run-up to the alert
    # (a memory climb before the OOM kill) counts as part of the problem.
    detection_lead_minutes: int = Field(default=10, ge=0, le=30)
    # The longest window looked at, so an incident open for days doesn't mean huge queries.
    max_window_hours: int = Field(default=6, ge=1, le=48)
    # Each call to a data source gives up after this long; that source then reports an error.
    http_timeout_seconds: float = Field(default=10.0, gt=0, le=60)

    # ---- Storing the RCA report (Milestone 5.2) ----
    # incident-manager only accepts reports with "Authorization: Bearer <token>". In the
    # cluster it comes from the hand-made Secret `investigator-rca-token` (docs/investigator.md).
    # Not set: investigations still run and return their report, but it is not stored.
    rca_token: SecretStr | None = Field(default=None, min_length=16)

    # ---- AI second opinion (Milestone 5.3, app/llm/) ----
    # none: no AI (the default). fake: scripted answers, free and offline (demos, tests).
    # anthropic: the Claude API - PAID, and sends the redacted evidence to Anthropic.
    # The rules' conclusion is always the official one; the AI answer is shown next to it.
    llm_provider: Literal["none", "fake", "anthropic"] = "none"
    llm_model: str = Field(default="claude-opus-5-5", min_length=1, max_length=100)
    # How hard the model thinks (Opus 5.5 always thinks; effort sets how much). More = dearer.
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # Only for anthropic. Not set: the AI step is skipped (the report says so), nothing fails.
    anthropic_api_key: SecretStr | None = Field(default=None, min_length=20)
    llm_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    # Thinking counts as output, so this caps the cost of one answer (128 000 is the model's max).
    llm_max_output_tokens: int = Field(default=8000, ge=1000, le=64000)
    # Spending guard: AI calls allowed in any rolling hour (per pod). 0 = never call.
    llm_max_calls_per_hour: int = Field(default=10, ge=0, le=1000)
    # Requests larger than this (characters, about 4 per token) are not sent.
    llm_max_prompt_chars: int = Field(default=200_000, ge=1000, le=2_000_000)
    # Which scripted answer the fake gives (app/llm/client.py, FakeLlmClient).
    llm_fake_script: Literal["auto", "disagree", "invented-evidence", "invented-number",
                             "unknown-cause", "uncited-root", "overconfident",
                             "malformed"] = "auto"

    # ---- Automatic investigation (Milestone 5.4, app/auto.py) ----
    # A loop asks incident-manager for new incidents and investigates each one once.
    # Off by default; the cluster's values file switches it on. Needs RCA_TOKEN (a stored
    # report is how "already investigated" is known).
    auto_investigation_enabled: bool = False
    # How often incident-manager is asked for new incidents.
    auto_poll_seconds: float = Field(default=30, ge=5, le=600)
    # Wait this long after an incident opens, so related alerts can attach to it first.
    auto_settle_seconds: float = Field(default=30, ge=0, le=600)
    # Older incidents are left alone (e.g. one still open after the PC was off for the night).
    auto_max_age_minutes: int = Field(default=120, ge=5, le=1440)
    # A failed investigation is retried on the next rounds, at most this many tries in all.
    auto_max_attempts: int = Field(default=3, ge=1, le=10)
    # Automatic runs never use a PAID AI provider unless this is true: with
    # LLM_PROVIDER=anthropic every new incident would otherwise cost money, with nobody asking.
    # (The free fake is used as configured.) CI rejects true in deploy/helm/values.
    auto_investigation_allow_paid_ai: bool = False

    # ---- Discord (5.4): a short RCA summary after each automatic investigation ----
    # The channel's webhook URL. It is a secret (anyone with it can post): from the hand-made
    # Secret `investigator-discord`, never in Git, never logged. Not set: no Discord message.
    discord_webhook_url: SecretStr | None = None

    @field_validator("discord_webhook_url", mode="before")
    @classmethod
    def _empty_means_unset(cls, value):
        return None if value in ("", None) else value

    # True when DISCORD_WEBHOOK_URL was set but isn't a Discord webhook (app/main.py logs it).
    _discord_url_rejected: bool = PrivateAttr(default=False)

    @model_validator(mode="after")
    def _only_discord_webhooks(self) -> "Settings":
        # Only Discord: the investigator must not post incident details anywhere else.
        # Not an error on purpose: pydantic's error message repeats the rejected value, which
        # would print the (secret) URL into the pod's log. Instead Discord is turned off and
        # app/main.py logs a warning that doesn't contain the value.
        url = self.discord_webhook_url
        if url is not None and not url.get_secret_value().startswith(DISCORD_WEBHOOK_PREFIXES):
            self.discord_webhook_url = None
            self._discord_url_rejected = True
        return self


@lru_cache
def get_settings() -> Settings:
    """Create the settings once and reuse them everywhere."""
    return Settings()
