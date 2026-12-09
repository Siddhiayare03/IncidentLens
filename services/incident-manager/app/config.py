"""Service configuration, read from environment variables (or a local .env file)."""

import uuid
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class StatsExclusion(BaseModel):
    """Why one incident is left out of GET /incidents/stats. The incident itself is untouched."""

    # all:    a test or verification incident: left out of every count and duration
    # timing: a real incident whose timestamps don't reflect what happened (e.g. its
    #         "resolved" message was lost): counted, but left out of MTTD / MTTA / MTTR
    scope: Literal["all", "timing"]
    reason: str = Field(min_length=10, max_length=500)


class Settings(BaseSettings):
    """Settings are validated when the service starts.

    Each field can be overridden by an environment variable with the same
    name in upper case, e.g. DATABASE_HOST=postgres.incidentlens.svc.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    service_name: str = "incident-manager"
    service_version: str = "0.10.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # "text" is easy to read on your PC; "json" is used in Kubernetes so Loki can parse it.
    log_format: Literal["text", "json"] = "text"
    # Send traces over OTLP (to OTEL_EXPORTER_OTLP_ENDPOINT). Off locally; on in Kubernetes.
    tracing_enabled: bool = False

    # ---------- PostgreSQL ----------
    database_host: str = "localhost"
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_name: str = "incidents"
    database_user: str = "incident_manager"
    # Required, no default: the service refuses to start without it.
    # SecretStr keeps it out of logs and error messages (it prints as '**********').
    database_password: SecretStr
    # Seconds to wait for a new connection before giving up (keeps /ready fast when the DB is down).
    database_connect_timeout: int = Field(default=3, ge=1, le=60)

    # ---------- Alertmanager webhook (Milestone 4.3) ----------
    # Required: Alertmanager must send "Authorization: Bearer <token>" with this value.
    webhook_token: SecretStr = Field(min_length=16)

    # ---------- RCA reports (Milestone 5.2) ----------
    # Required: the investigator must send "Authorization: Bearer <token>" with this value to
    # store a report. A different token from the webhook's: each caller can only do its own job.
    rca_token: SecretStr = Field(min_length=16)
    # Service importance for severity classification (app/classification.py): 1 = most
    # important. Services not listed are tier 2. As an env variable, JSON:
    #   SERVICE_TIERS='{"orders": 1, "payments": 1}'
    # postgres is tier 1 because orders (tier 1) can't work without it (Milestone 4.5).
    service_tiers: dict[str, int] = {"orders": 1, "payments": 1, "inventory": 2,
                                     "incident-manager": 2, "postgres": 1}
    # If a service's alert fires again within this many minutes after its incident was
    # resolved, the same incident is reopened instead of opening a new one (flapping).
    reopen_window_minutes: int = Field(default=30, ge=0, le=1440)
    # A firing alert that Alertmanager hasn't re-sent for this many hours lost its "resolved"
    # notification (Alertmanager re-sends firing alerts every hour to this webhook). It is
    # treated as resolved when a new alert arrives for the service (app/alert_ingest.py).
    stale_alert_hours: int = Field(default=3, ge=2, le=72)

    # ---------- Postmortem drafts (Milestone 4.4) ----------
    # Alerts carry a runbook path (e.g. docs/runbooks/incidentlens-service-down.md); the
    # postmortem draft links to it under this address.
    runbook_base_url: str = "https://github.com/Siddhiayare03/IncidentLens/blob/main"

    # ---------- Remediation (C4, app/remediations.py) ----------
    # Two more tokens, each for one caller (least privilege):
    # - REMEDIATOR_TOKEN: the remediator proposes fixes, claims approved ones, reports outcomes.
    # - APPROVAL_TOKEN:   a PERSON approves or rejects (scripts/remediation/remediate.ps1 reads it
    #                     from its Secret at the moment of approval). Never given to any pod but
    #                     this one, so no program can approve its own proposal.
    # Optional: without them the remediation endpoints answer 503 and everything else works.
    # Hand-made Secrets, never in Git: docs/remediation.md, "Create the tokens".
    remediator_token: SecretStr | None = Field(default=None, min_length=16)
    approval_token: SecretStr | None = Field(default=None, min_length=16)
    # A proposal nobody decides on within this time expires (the situation has moved on).
    remediation_proposal_ttl_minutes: int = Field(default=60, ge=5, le=1440)
    # An approval is valid this long: the remediator must start within it, or it expires.
    remediation_approval_ttl_minutes: int = Field(default=15, ge=1, le=120)
    # A remediation still "running" after this long lost its executor (pod restarted): failed.
    remediation_running_timeout_minutes: int = Field(default=30, ge=5, le=240)

    # ---------- Statistics exclusions (C1) ----------
    # Incidents left out of GET /incidents/stats, each with a scope and a written reason.
    # Kept in Git (deploy/helm/values/incident-manager.yaml), so every exclusion is reviewed;
    # the incident records are never changed. ?include_excluded=true shows the raw numbers.
    # As an env variable, JSON:
    #   STATS_EXCLUSIONS='{"<incident id>": {"scope": "all", "reason": "Test alert sent by hand"}}'
    stats_exclusions: dict[uuid.UUID, StatsExclusion] = Field(default_factory=dict, max_length=200)

    def database_url(self) -> URL:
        """The SQLAlchemy connection URL. URL.create escapes special characters in the password."""
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.database_user,
            password=self.database_password.get_secret_value(),
            host=self.database_host,
            port=self.database_port,
            database=self.database_name,
        )


@lru_cache
def get_settings() -> Settings:
    """Create the settings once and reuse them everywhere."""
    return Settings()
