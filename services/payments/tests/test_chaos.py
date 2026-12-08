"""Tests for the chaos switches (app/chaos.py).

The request-fault dependency reads app.main.chaos_config on every request, so each test turns a switch
on through the `chaos` fixture, which always turns everything off again afterwards.
"""

import logging
import threading
import time

import pytest
from prometheus_client import REGISTRY
from pydantic import ValidationError

from app import chaos as chaos_module
from app.chaos import BackgroundFaults, ChaosConfig, leak_memory, log_active_faults
from app.config import Settings
from app.main import chaos_config

VALID_PAYMENT = {"order_id": "order-1", "amount": "10.00", "currency": "EUR"}


@pytest.fixture
def chaos():
    """The live chaos config, reset to 'all off' after the test."""
    yield chaos_config
    chaos_config.latency_ms = 0
    chaos_config.error_rate = 0.0
    chaos_config.memory_leak_mb_per_min = 0
    chaos_config.cpu_burn = False


def sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


# ---------- Defaults and validation ----------

def test_all_switches_are_off_by_default(monkeypatch):
    for name in ("CHAOS_LATENCY_MS", "CHAOS_ERROR_RATE", "CHAOS_MEMORY_LEAK_MB_PER_MIN", "CHAOS_CPU_BURN"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert settings.chaos_latency_ms == 0
    assert settings.chaos_error_rate == 0.0
    assert settings.chaos_memory_leak_mb_per_min == 0
    assert settings.chaos_cpu_burn is False


def test_switches_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("CHAOS_LATENCY_MS", "800")
    monkeypatch.setenv("CHAOS_ERROR_RATE", "0.25")
    monkeypatch.setenv("CHAOS_MEMORY_LEAK_MB_PER_MIN", "30")
    monkeypatch.setenv("CHAOS_CPU_BURN", "true")
    settings = Settings(_env_file=None)
    assert settings.chaos_latency_ms == 800
    assert settings.chaos_error_rate == 0.25
    assert settings.chaos_memory_leak_mb_per_min == 30
    assert settings.chaos_cpu_burn is True


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CHAOS_LATENCY_MS", "-1"),
        ("CHAOS_LATENCY_MS", "10001"),
        ("CHAOS_ERROR_RATE", "1.5"),
        ("CHAOS_ERROR_RATE", "-0.1"),
        ("CHAOS_MEMORY_LEAK_MB_PER_MIN", "101"),
        ("CHAOS_CPU_BURN", "maybe"),
    ],
)
def test_out_of_range_values_are_refused(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_active_lists_only_the_switches_that_are_on():
    assert ChaosConfig().active() == []
    assert ChaosConfig(latency_ms=800, error_rate=0.25).active() == ["latency 800 ms", "error rate 25%"]


# ---------- Request faults ----------

def test_no_fault_by_default(client, chaos):
    assert client.post("/payments", json=VALID_PAYMENT).status_code == 201


def test_latency_is_added_and_measured(client, chaos):
    chaos.latency_ms = 200
    labels = {"method": "GET", "route": "/payments"}
    before = sample("http_request_duration_seconds_sum", labels)

    start = time.perf_counter()
    response = client.get("/payments")
    elapsed = time.perf_counter() - start

    assert response.status_code == 200
    assert elapsed >= 0.2
    # Measured by RequestMiddleware like a real slow request: the latency alerts see it.
    assert sample("http_request_duration_seconds_sum", labels) - before >= 0.2


def test_error_rate_one_fails_every_request_and_counts_it(client, chaos):
    chaos.error_rate = 1.0
    labels = {"method": "POST", "route": "/payments", "status": "500"}
    before = sample("http_requests_total", labels)

    response = client.post("/payments", json=VALID_PAYMENT)

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert sample("http_requests_total", labels) == before + 1
    # The payment was never processed.
    chaos.error_rate = 0.0
    assert client.get("/payments").json() == []


def test_error_rate_fails_roughly_that_share(client, chaos):
    chaos.error_rate = 0.5
    statuses = [client.get("/payments").status_code for _ in range(200)]
    failures = statuses.count(500)
    # 50% of 200 = 100; the chance of falling outside 60-140 is far below one in a million.
    assert 60 <= failures <= 140
    assert set(statuses) == {200, 500}


@pytest.mark.parametrize("path", ["/health", "/ready", "/metrics"])
def test_probes_and_metrics_are_never_affected(client, chaos, path):
    chaos.latency_ms = 2000
    chaos.error_rate = 1.0
    start = time.perf_counter()
    assert client.get(path).status_code == 200
    assert time.perf_counter() - start < 1


def test_injected_error_is_logged_like_a_real_one(client, chaos, caplog):
    chaos.error_rate = 1.0
    with caplog.at_level(logging.INFO, logger="app.access"):
        client.get("/payments")
    record = next(r for r in caplog.records if r.name == "app.access")
    assert record.levelno == logging.ERROR
    assert record.status == 500


# ---------- Background faults ----------

def test_leak_memory_keeps_allocating_until_stopped():
    stop = threading.Event()
    held: list[bytes] = []
    # 6000 MB/min = 1 MiB every 10 ms.
    thread = threading.Thread(target=leak_memory, args=(6000, stop, held), daemon=True)
    thread.start()
    time.sleep(0.3)
    stop.set()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert len(held) >= 5
    assert all(len(chunk) == chaos_module.MIB for chunk in held)


def test_leak_memory_stops_at_the_safety_cap(monkeypatch, caplog):
    monkeypatch.setattr(chaos_module, "MAX_LEAK_MB", 3)
    stop = threading.Event()
    held: list[bytes] = []
    with caplog.at_level(logging.WARNING, logger="app.chaos"):
        leak_memory(60000, stop, held)   # returns by itself once the cap is reached
    assert len(held) == 3
    assert "safety cap" in caplog.text


def test_background_faults_start_only_what_is_on():
    assert _started(ChaosConfig()) == []
    assert _started(ChaosConfig(memory_leak_mb_per_min=1)) == ["chaos-leak_memory"]
    assert _started(ChaosConfig(cpu_burn=True)) == ["chaos-burn_cpu"]


def test_cpu_burn_runs_in_its_own_process_and_is_stopped():
    faults = BackgroundFaults(ChaosConfig(cpu_burn=True))
    faults.start()
    process = faults.processes[0]
    assert faults.threads == []          # nothing competes with the server for the GIL
    assert process.pid is not None
    time.sleep(0.2)
    assert process.is_alive()
    faults.stop()
    assert not process.is_alive()


def _started(config: ChaosConfig) -> list[str]:
    faults = BackgroundFaults(config)
    faults.start()
    names = [t.name for t in faults.threads] + [p.name for p in faults.processes]
    faults.stop()
    assert all(not t.is_alive() for t in faults.threads)
    assert all(not p.is_alive() for p in faults.processes)
    assert faults.held == []
    return names


def test_startup_warning_only_when_a_fault_is_on(caplog):
    with caplog.at_level(logging.WARNING, logger="app.chaos"):
        log_active_faults(ChaosConfig())
    assert caplog.text == ""
    with caplog.at_level(logging.WARNING, logger="app.chaos"):
        log_active_faults(ChaosConfig(latency_ms=800))
    assert "CHAOS EXPERIMENT ACTIVE: latency 800 ms" in caplog.text
