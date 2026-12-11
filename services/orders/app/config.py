"""Service configuration, read from environment variables (or a local .env file)."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    """Settings are validated when the service starts.

    Each field can be overridden by an environment variable with the same
    name in upper case, e.g. LOG_LEVEL=DEBUG.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    service_name: str = "orders"
    service_version: str = "1.0.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # "text" is easy to read on your PC; "json" is used in Kubernetes so Loki can parse it.
    log_format: Literal["text", "json"] = "text"
    # Send traces over OTLP (to OTEL_EXPORTER_OTLP_ENDPOINT). Off locally; on in Kubernetes.
    tracing_enabled: bool = False

    # ---------- PostgreSQL (Milestone 4.5) ----------
    database_host: str = "localhost"
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_name: str = "orders"
    database_user: str = "orders"
    # Required, no default: the service refuses to start without it.
    # SecretStr keeps it out of logs and error messages (it prints as '**********').
    database_password: SecretStr
    # Seconds to wait for a new connection before giving up.
    database_connect_timeout: int = Field(default=3, ge=1, le=60)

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
