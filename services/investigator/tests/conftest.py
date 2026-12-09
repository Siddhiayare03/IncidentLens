"""Shared pytest fixtures: the fake world and an API client wired to it."""

import asyncio
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.collectors.base import CollectContext, parse_time
from app.collectors.incident import investigation_window
from app.config import Settings
from app.main import app
from app.routes import Clients, get_clients
from tests.fakes import NOW, FakeWorld


@pytest.fixture
def world() -> FakeWorld:
    return FakeWorld()


@pytest.fixture
def settings() -> Settings:
    return Settings()


@pytest.fixture
def client(world: FakeWorld) -> Iterator[TestClient]:
    """The API, with every data source replaced by the fake world."""
    http, kube = world.clients()
    app.dependency_overrides[get_clients] = lambda: Clients(http=http, kube=kube)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def make_ctx(world: FakeWorld, settings: Settings):
    """Build the context a collector gets, for the fake incident."""
    def build(**incident_overrides) -> CollectContext:
        incident = {**world.incident, **incident_overrides}
        http, kube = world.clients()
        return CollectContext(
            incident=incident, service=incident["service"], namespace="incidentlens",
            window=investigation_window(incident, settings, NOW),
            incident_started=parse_time(incident["started_at"]),
            settings=settings, http=http, kube=kube,
        )
    return build


def run(coro):
    """Run one coroutine from a plain test function."""
    return asyncio.run(coro)
