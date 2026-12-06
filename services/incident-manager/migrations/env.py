"""Alembic runs this file for every migration command.

It connects to the database and applies the migration scripts in migrations/versions/.
The connection comes from one of two places:
- a connection passed in by Python code (app/migrate.py and the tests do this), or
- the service's own settings (DATABASE_HOST, DATABASE_PASSWORD, ...) when you run
  the `alembic` command yourself.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from app.db_models import Base

config = context.config

# Use the logging settings from alembic.ini when run from the command line.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# The tables as the Python code describes them (used by `alembic revision --autogenerate`).
target_metadata = Base.metadata


def run_migrations(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


connection = config.attributes.get("connection")
if connection is not None:
    run_migrations(connection)
else:
    from app.config import get_settings

    engine = create_engine(get_settings().database_url())
    with engine.connect() as conn:
        run_migrations(conn)
    engine.dispose()
