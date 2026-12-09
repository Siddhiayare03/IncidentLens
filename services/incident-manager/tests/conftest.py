"""Shared pytest fixtures.

The tests use a real PostgreSQL, not a fake: testcontainers starts a throwaway
Postgres container (same image as in the cluster) once for the whole test run,
and removes it afterwards. Docker Desktop must be running.
"""

import os

# Settings require a database password. Set a dummy one before the app is imported;
# the tests never use it (they connect to the test container instead).
os.environ.setdefault("DATABASE_PASSWORD", "unused-in-tests")
os.environ.setdefault("WEBHOOK_TOKEN", "test-webhook-token-0123456789")
os.environ.setdefault("RCA_TOKEN", "test-rca-token-0123456789")
os.environ.setdefault("REMEDIATOR_TOKEN", "test-remediator-token-0123456789")
os.environ.setdefault("APPROVAL_TOKEN", "test-approval-token-0123456789")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402
from sqlalchemy import Engine, create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app import migrate  # noqa: E402
from app.db import get_session, make_engine  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import app  # noqa: E402

# Keep in step with deploy/postgres/statefulset.yaml.
POSTGRES_IMAGE = "postgres:19.0-trixie"


@pytest.fixture(scope="session")
def _session_span_exporter() -> InMemorySpanExporter:
    """Collect spans in memory instead of sending them anywhere.

    OpenTelemetry allows the global tracer provider to be set only once per process,
    so it is created once for the whole test session.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter


@pytest.fixture
def span_exporter(_session_span_exporter: InMemorySpanExporter) -> InMemorySpanExporter:
    """The in-memory span collector, emptied before each test."""
    _session_span_exporter.clear()
    return _session_span_exporter


@pytest.fixture(scope="session")
def postgres_settings(_session_span_exporter) -> Settings:
    """Start the PostgreSQL container once; return settings that point at it."""
    from testcontainers.community.postgres import PostgresContainer

    container = PostgresContainer(
        POSTGRES_IMAGE, username="incident_manager", password="test-password", dbname="incidents",
    )
    container.start()
    try:
        yield Settings(
            database_host=container.get_container_host_ip(),
            database_port=int(container.get_exposed_port(5432)),
            database_password="test-password",
        )
    finally:
        container.stop()


@pytest.fixture(scope="session")
def engine(postgres_settings: Settings) -> Engine:
    """An engine for the test database, with the schema created by the real migrations."""
    engine = make_engine(postgres_settings)
    migrate.upgrade(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(engine: Engine) -> Session:
    """A session on an empty database (every test starts clean)."""
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE incidents, incident_events, incident_alerts, rca_reports, remediations, remediation_audit RESTART IDENTITY"))
    with sessionmaker(bind=engine, expire_on_commit=False)() as session:
        yield session


@pytest.fixture
def client(engine: Engine) -> TestClient:
    """A test client whose requests use the (emptied) test database."""
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE incidents, incident_events, incident_alerts, rca_reports, remediations, remediation_audit RESTART IDENTITY"))
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    def test_session():
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = test_session
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture(scope="session")
def unreachable_engine() -> Engine:
    """An engine pointing at a port where no database listens (connection refused)."""
    engine = create_engine(
        "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none",
        connect_args={"connect_timeout": 1},
    )
    yield engine
    engine.dispose()


@pytest.fixture
def client_without_database(unreachable_engine: Engine) -> TestClient:
    """A test client whose database is down. Unhandled errors become 500 responses."""
    session_factory = sessionmaker(bind=unreachable_engine)

    def broken_session():
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = broken_session
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()
