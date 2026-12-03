"""Shared pytest fixtures."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.storage import InventoryStore, get_store


@pytest.fixture
def client() -> TestClient:
    """A test client that uses a fresh store (sample items only) for every test."""
    fresh_store = InventoryStore()
    app.dependency_overrides[get_store] = lambda: fresh_store
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
