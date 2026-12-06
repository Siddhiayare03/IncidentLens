"""Tests for JSON log formatting and the per-request access log."""

import json
import logging

import pytest

from app.logging_config import JsonFormatter, setup_logging

ACCESS_LOGGER = "app.access"


def make_record(message: str = "hello", level: int = logging.INFO, **extra) -> logging.LogRecord:
    record = logging.LogRecord("test.logger", level, __file__, 1, message, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def access_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == ACCESS_LOGGER]


# ---------- JsonFormatter ----------

def test_json_formatter_writes_one_json_object_with_standard_fields():
    line = JsonFormatter("incident-manager").format(make_record("Created incident 1"))

    entry = json.loads(line)
    assert "\n" not in line
    assert entry["level"] == "INFO"
    assert entry["service"] == "incident-manager"
    assert entry["logger"] == "test.logger"
    assert entry["message"] == "Created incident 1"
    assert entry["timestamp"].endswith("Z")


def test_json_formatter_includes_extra_fields():
    entry = json.loads(JsonFormatter("incident-manager").format(make_record(status=404, route="/incidents/{incident_id}")))

    assert entry["status"] == 404
    assert entry["route"] == "/incidents/{incident_id}"


def test_json_formatter_drops_uvicorn_color_message():
    entry = json.loads(JsonFormatter("incident-manager").format(make_record(color_message="\x1b[36m1\x1b[0m")))

    assert "color_message" not in entry


def test_json_formatter_includes_exception_traceback():
    try:
        raise ValueError("boom")
    except ValueError:
        record = make_record("failed", logging.ERROR)
        record.exc_info = __import__("sys").exc_info()

    entry = json.loads(JsonFormatter("incident-manager").format(record))

    assert "ValueError: boom" in entry["exception"]


def test_json_formatter_handles_values_json_cannot_encode():
    from decimal import Decimal

    entry = json.loads(JsonFormatter("incident-manager").format(make_record(amount=Decimal("9.99"))))

    assert entry["amount"] == "9.99"


# ---------- setup_logging ----------

@pytest.fixture
def restore_root_logger():
    """setup_logging replaces the root handlers; put the originals back afterwards."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    yield
    root.handlers, root.level = saved_handlers, saved_level


@pytest.mark.usefixtures("restore_root_logger")
def test_setup_logging_json_writes_json_to_stdout(capsys):
    setup_logging("INFO", "json", "incident-manager")

    logging.getLogger("some.module").info("ready")

    entry = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert entry["message"] == "ready"
    assert entry["service"] == "incident-manager"


@pytest.mark.usefixtures("restore_root_logger")
def test_setup_logging_text_writes_readable_lines(capsys):
    setup_logging("INFO", "text", "incident-manager")

    logging.getLogger("some.module").info("ready")

    out = capsys.readouterr().out
    assert "INFO [some.module] ready" in out


@pytest.mark.usefixtures("restore_root_logger")
def test_setup_logging_respects_level(capsys):
    setup_logging("WARNING", "text", "incident-manager")

    logging.getLogger("some.module").info("hidden")

    assert "hidden" not in capsys.readouterr().out


# ---------- Access log (RequestMiddleware) ----------

def test_successful_request_is_logged_with_fields(client, caplog):
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)

    client.get("/incidents")

    [record] = access_records(caplog)
    assert record.levelno == logging.INFO
    assert record.method == "GET"
    assert record.route == "/incidents"
    assert record.path == "/incidents"
    assert record.status == 200
    assert record.duration_ms >= 0
    assert record.getMessage().startswith("GET /incidents 200 ")


def test_client_error_is_logged_as_warning_with_real_path(client, caplog):
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)

    client.get("/incidents/00000000-0000-0000-0000-000000000000")

    [record] = access_records(caplog)
    assert record.levelno == logging.WARNING
    assert record.status == 404
    assert record.route == "/incidents/{incident_id}"
    assert record.path == "/incidents/00000000-0000-0000-0000-000000000000"


def test_probe_and_metrics_requests_are_not_logged(client, caplog):
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)

    for path in ("/health", "/ready", "/metrics"):
        client.get(path)

    assert access_records(caplog) == []
