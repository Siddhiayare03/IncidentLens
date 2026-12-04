"""Service configuration, read from environment variables (or a local .env file)."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings are validated when the service starts.

    Each field can be overridden by an environment variable with the same
    name in upper case, e.g. LOG_LEVEL=DEBUG.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    service_name: str = "inventory"
    service_version: str = "0.5.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # "text" is easy to read on your PC; "json" is used in Kubernetes so Loki can parse it.
    log_format: Literal["text", "json"] = "text"
    # Send traces over OTLP (to OTEL_EXPORTER_OTLP_ENDPOINT). Off locally; on in Kubernetes.
    tracing_enabled: bool = False


@lru_cache
def get_settings() -> Settings:
    """Create the settings once and reuse them everywhere."""
    return Settings()
