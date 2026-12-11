"""Service configuration, read from environment variables (or a local .env file)."""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings are validated when the service starts.

    Each field can be overridden by an environment variable with the same
    name in upper case, e.g. LOG_LEVEL=DEBUG.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    service_name: str = "payments"
    service_version: str = "1.0.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # "text" is easy to read on your PC; "json" is used in Kubernetes so Loki can parse it.
    log_format: Literal["text", "json"] = "text"
    # Send traces over OTLP (to OTEL_EXPORTER_OTLP_ENDPOINT). Off locally; on in Kubernetes.
    tracing_enabled: bool = False

    # ---------- Chaos switches (Milestone 4.6), all OFF by default: app/chaos.py ----------
    # Never set them in deploy/helm/values (CI refuses it); only during a drill (docs/chaos.md).
    # Out-of-range values stop the service from starting, like any invalid setting.
    chaos_latency_ms: int = Field(default=0, ge=0, le=10_000)
    chaos_error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    chaos_memory_leak_mb_per_min: int = Field(default=0, ge=0, le=100)
    chaos_cpu_burn: bool = False


@lru_cache
def get_settings() -> Settings:
    """Create the settings once and reuse them everywhere."""
    return Settings()
