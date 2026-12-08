"""Tests for the load test's own logic (no services are called)."""

import importlib
from types import SimpleNamespace

import pytest

import locustfile
from locustfile import MAX_USERS, expect, parse_stages


class FakeResponse(SimpleNamespace):
    """Stands in for Locust's response: records success() / failure()."""

    def __init__(self, status_code: int):
        super().__init__(status_code=status_code, result=None)

    def success(self):
        self.result = "success"

    def failure(self, message):
        self.result = message


@pytest.mark.parametrize("status, ok, expected", [
    (200, (200,), "success"),
    (404, (404,), "success"),
    (422, (422,), "success"),
    (500, (200,), "unexpected status 500"),
    (200, (404,), "unexpected status 200"),   # a missing order that suddenly exists is wrong too
    (0, (200,), "unexpected status 0"),       # Locust uses 0 for connection errors
])
def test_expect_marks_only_expected_statuses_as_success(status, ok, expected):
    response = FakeResponse(status)
    expect(response, *ok)
    assert response.result == expected


def test_parse_stages_builds_end_times():
    assert parse_stages("10,25,50", 180) == [(180, 10), (360, 25), (540, 50)]


def test_parse_stages_caps_users():
    assert parse_stages("50,500", 60) == [(60, 50), (120, MAX_USERS)]


def test_parse_stages_ignores_spaces_and_empty_items():
    assert parse_stages(" 5, 10 ,", 30) == [(30, 5), (60, 10)]


@pytest.mark.parametrize("users, seconds", [
    ("", 180),          # no stages
    ("10,0", 180),      # zero users
    ("10,-5", 180),     # negative users
    ("10", 10),         # stage too short for Prometheus to measure
])
def test_parse_stages_rejects_bad_input(users, seconds):
    with pytest.raises(ValueError):
        parse_stages(users, seconds)


def test_parse_stages_rejects_non_numbers():
    with pytest.raises(ValueError):
        parse_stages("ten", 180)


def test_no_step_shape_unless_asked(monkeypatch):
    monkeypatch.delenv("LOAD_PROFILE", raising=False)
    module = importlib.reload(locustfile)
    assert not hasattr(module, "StepLoad")


def test_step_shape_follows_stages_then_stops(monkeypatch):
    monkeypatch.setenv("LOAD_PROFILE", "step")
    monkeypatch.setenv("STEP_USERS", "10,40")
    monkeypatch.setenv("STEP_SECONDS", "60")
    module = importlib.reload(locustfile)
    shape = module.StepLoad()
    for run_time, expected in [(0, (10, 1)), (59, (10, 1)), (60, (40, 4)), (119, (40, 4)), (120, None)]:
        shape.get_run_time = lambda t=run_time: t
        assert shape.tick() == expected
    monkeypatch.delenv("LOAD_PROFILE")
    importlib.reload(locustfile)


def test_each_service_has_its_own_user_class():
    hosts = {cls.host for cls in (locustfile.OrdersUser, locustfile.PaymentsUser, locustfile.InventoryUser)}
    assert hosts == {"http://orders:8001", "http://payments:8002", "http://inventory:8003"}
