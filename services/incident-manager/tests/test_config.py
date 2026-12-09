"""Tests for configuration: required settings and the database URL."""

import pytest
from pydantic import ValidationError

from app.config import Settings


def test_database_password_is_required(monkeypatch):
    monkeypatch.delenv("DATABASE_PASSWORD", raising=False)

    with pytest.raises(ValidationError, match="database_password"):
        Settings(_env_file=None)


def test_password_is_hidden_when_settings_are_printed():
    settings = Settings(database_password="s3cret", webhook_token="w" * 16)

    assert "s3cret" not in repr(settings)
    assert "s3cret" not in str(settings.database_url())  # URL prints the password as ***


def test_database_url_escapes_special_characters():
    settings = Settings(webhook_token="w" * 16, database_password="p@ss:w/rd", database_host="postgres.incidentlens.svc")

    url = settings.database_url()

    assert url.password == "p@ss:w/rd"
    assert url.render_as_string(hide_password=False) == (
        "postgresql+psycopg://incident_manager:p%40ss%3Aw%2Frd@postgres.incidentlens.svc:5432/incidents"
    )


def test_invalid_port_is_rejected():
    with pytest.raises(ValidationError):
        Settings(database_password="x", webhook_token="w" * 16, database_port=70000)


def test_rca_token_is_required_and_long(monkeypatch):
    monkeypatch.delenv("RCA_TOKEN", raising=False)
    with pytest.raises(ValidationError, match="rca_token"):
        Settings(_env_file=None, database_password="x", webhook_token="w" * 16)
    with pytest.raises(ValidationError, match="rca_token"):
        Settings(_env_file=None, database_password="x", webhook_token="w" * 16, rca_token="short")
