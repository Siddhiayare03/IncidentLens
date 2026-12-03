"""Shared pytest fixtures."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.storage import PaymentStore, get_store


@pytest.fixture
def client() -> TestClient:
    """A test client that uses a fresh, empty store for every test."""
    fresh_store = PaymentStore()
    app.dependency_overrides[get_store] = lambda: fresh_store
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
