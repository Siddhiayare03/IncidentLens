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

    assert version == "0004"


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


def test_0002_upgrades_a_database_that_already_has_incidents(postgres_settings):
    """Migration 0002 runs on databases with real data: existing rows must survive it."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    # A separate, empty database, so the shared test database isn't touched.
    admin = create_engine(postgres_settings.database_url(), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS migration_test"))
        conn.execute(text("CREATE DATABASE migration_test"))
    admin.dispose()
    engine = create_engine(postgres_settings.model_copy(update={"database_name": "migration_test"})
                           .database_url())

    def migrate_to(target: str, direction=command.upgrade) -> None:
        config = Config(str(migrate.ALEMBIC_INI))
        config.attributes["configure_logger"] = False
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            direction(config, target)

    try:
        migrate_to("0001")
        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO incidents (id, title, service, severity, status, started_at, created_at, updated_at)
                VALUES ('11111111-1111-1111-1111-111111111111', 'old', 'orders', 'sev3', 'open', now(), now(), now())
            """))
            conn.execute(text("""
                INSERT INTO incident_events (incident_id, at, kind, message, actor)
                VALUES ('11111111-1111-1111-1111-111111111111', now(), 'created', 'opened', 'api')
            """))

        migrate_to("0002")
        with engine.connect() as conn:
            row = conn.execute(text("SELECT title, source, dedup_key, detected_at FROM incidents")).one()
            events = conn.execute(text("SELECT count(*) FROM incident_events")).scalar_one()
        assert tuple(row) == ("old", "manual", None, None)
        assert events == 1

        # The previous code version doesn't know `source`: its inserts must still work.
        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO incidents (id, title, service, severity, status, started_at, created_at, updated_at)
                VALUES ('22222222-2222-2222-2222-222222222222', 'from old code', 'orders', 'sev4', 'open', now(), now(), now())
            """))
            assert conn.execute(text(
                "SELECT source FROM incidents WHERE title = 'from old code'")).scalar_one() == "manual"
            conn.execute(text("DELETE FROM incidents WHERE title = 'from old code'"))

        # And back: downgrade removes the new parts, keeps the old data.
        migrate_to("0001", command.downgrade)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT title FROM incidents")).scalar_one() == "old"
            assert "incident_alerts" not in inspect(conn).get_table_names()
    finally:
        engine.dispose()


def test_0003_upgrades_and_downgrades_with_data(postgres_settings):
    """Migration 0003 adds rca_reports and the rca_attached event kind; downgrade removes both."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    admin = create_engine(postgres_settings.database_url(), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS migration_test_0003"))
        conn.execute(text("CREATE DATABASE migration_test_0003"))
    admin.dispose()
    engine = create_engine(postgres_settings.model_copy(update={"database_name": "migration_test_0003"})
                           .database_url())

    def migrate_to(target: str, direction=command.upgrade) -> None:
        config = Config(str(migrate.ALEMBIC_INI))
        config.attributes["configure_logger"] = False
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            direction(config, target)

    incident = "33333333-3333-3333-3333-333333333333"
    try:
        migrate_to("0002")
        with engine.begin() as conn:
            conn.execute(text(f"""
                INSERT INTO incidents (id, title, service, severity, status, started_at, created_at, updated_at)
                VALUES ('{incident}', 'old', 'orders', 'sev3', 'open', now(), now(), now())
            """))

        migrate_to("0003")
        with engine.begin() as conn:
            conn.execute(text(f"""
                INSERT INTO incident_events (incident_id, at, kind, message, actor)
                VALUES ('{incident}', now(), 'rca_attached', 'RCA', 'investigator')
            """))
            conn.execute(text(f"""
                INSERT INTO rca_reports (incident_id, created_at, method, conclusion, summary, report)
                VALUES ('{incident}', now(), 'rules-v1', 'inconclusive', 's', '{{}}')
            """))
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text(f"""
                    INSERT INTO rca_reports (incident_id, created_at, method, conclusion, confidence, summary, report)
                    VALUES ('{incident}', now(), 'rules-v1', 'root_cause', 2.0, 's', '{{}}')
                """))

        migrate_to("0002", command.downgrade)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT title FROM incidents")).scalar_one() == "old"
            assert conn.execute(text("SELECT count(*) FROM incident_events WHERE kind = 'rca_attached'")).scalar_one() == 0
            assert "rca_reports" not in inspect(conn).get_table_names()
    finally:
        engine.dispose()
