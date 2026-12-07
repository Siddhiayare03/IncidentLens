"""Tests for the database schema, the migrations and the migrate command."""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError

from app import migrate
from app.db_models import Base


def test_migrations_create_exactly_the_tables_the_code_expects(engine):
    # Every difference between the real database (built by the migrations) and
    # app/db_models.py. A forgotten migration would show up here.
    with engine.connect() as conn:
        differences = compare_metadata(MigrationContext.configure(conn), Base.metadata)

    assert differences == []


def test_database_is_at_the_latest_migration(engine):
    with engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()

    assert version == "0001"


def test_running_migrations_again_is_safe(engine):
    migrate.upgrade(engine)

    assert {"orders", "alembic_version"} <= set(inspect(engine).get_table_names())


@pytest.mark.parametrize("quantity, status", [(0, "created"), (101, "created"), (1, "shipped")])
def test_database_rejects_invalid_rows_even_without_the_api(engine, quantity, status):
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO orders (id, customer_id, item_id, quantity, status, created_at)
                VALUES (gen_random_uuid(), 'c', 'i', :q, :s, now())
            """), {"q": quantity, "s": status})


def test_wait_for_database_retries_then_gives_up(unreachable_engine, caplog):
    with pytest.raises(OperationalError):
        migrate.wait_for_database(unreachable_engine, attempts=3, delay=0)

    assert len([r for r in caplog.records if "not reachable yet" in r.getMessage()]) == 2


def test_downgrade_removes_the_table_and_upgrade_restores_it(postgres_settings):
    """Run on a separate database, so the shared test database isn't touched."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    admin = create_engine(postgres_settings.database_url(), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS migration_test"))
        conn.execute(text("CREATE DATABASE migration_test"))
    scratch = create_engine(postgres_settings.database_url().set(database="migration_test"))
    try:
        migrate.upgrade(scratch)
        config = Config(str(migrate.ALEMBIC_INI))
        config.attributes["configure_logger"] = False
        with scratch.begin() as conn:
            config.attributes["connection"] = conn
            command.downgrade(config, "base")
        assert "orders" not in inspect(scratch).get_table_names()

        migrate.upgrade(scratch)
        assert "orders" in inspect(scratch).get_table_names()
    finally:
        scratch.dispose()
        with admin.connect() as conn:
            conn.execute(text("DROP DATABASE migration_test"))
        admin.dispose()
