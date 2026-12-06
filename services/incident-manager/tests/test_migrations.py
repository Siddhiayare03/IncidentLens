"""Tests for the database schema, the migrations and the migrate command."""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError

from app import migrate
from app.db_models import Base


def test_migrations_create_exactly_the_tables_the_code_expects(engine):
    # compare_metadata lists every difference between the real database (built by the
    # migrations) and app/db_models.py. A forgotten migration would show up here.
    with engine.connect() as conn:
        differences = compare_metadata(MigrationContext.configure(conn), Base.metadata)

    assert differences == []


def test_database_is_at_the_latest_migration(engine):
    with engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()

    assert version == "0001"


def test_running_migrations_again_is_safe(engine):
    migrate.upgrade(engine)  # already up to date: must do nothing and not fail

    assert {"incidents", "incident_events", "alembic_version"} <= set(inspect(engine).get_table_names())


@pytest.mark.parametrize("column, value", [("severity", "critical"), ("status", "done")])
def test_database_rejects_invalid_values_even_without_the_api(engine, db_session, column, value):
    # CHECK constraints protect the data even if another program writes to the table.
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(text(f"""
                INSERT INTO incidents (id, title, service, severity, status,
                                       started_at, created_at, updated_at)
                VALUES (gen_random_uuid(), 't', 's',
                        {"'" + value + "'" if column == "severity" else "'sev1'"},
                        {"'" + value + "'" if column == "status" else "'open'"},
                        now(), now(), now())
            """))


def test_deleting_an_incident_deletes_its_timeline(engine, client):
    iid = client.post("/incidents", json={"title": "t", "service": "s", "severity": "sev4"}).json()["id"]

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM incidents WHERE id = :id"), {"id": iid})
        remaining = conn.execute(text("SELECT count(*) FROM incident_events")).scalar_one()

    assert remaining == 0


def test_wait_for_database_retries_then_gives_up(unreachable_engine, caplog):
    with pytest.raises(OperationalError):
        migrate.wait_for_database(unreachable_engine, attempts=3, delay=0)

    assert len([r for r in caplog.records if "not reachable yet" in r.getMessage()]) == 2


def test_wait_for_database_returns_when_database_answers(engine):
    migrate.wait_for_database(engine, attempts=1)
