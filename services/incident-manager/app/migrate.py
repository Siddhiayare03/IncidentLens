"""Bring the database schema up to date: `python -m app.migrate`.

In Kubernetes this runs in an init container before the service starts
(deploy/helm/values/incident-manager.yaml). It:
1. waits until PostgreSQL accepts connections (it may still be starting), then
2. runs every Alembic migration the database doesn't have yet ("alembic upgrade head").

Running it again is safe: when the schema is current, there is nothing to do.
"""

import logging
import sys
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError

from app.config import get_settings

ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"

logger = logging.getLogger("app.migrate")


def wait_for_database(engine: Engine, attempts: int = 30, delay: float = 2.0) -> None:
    """Try to connect up to `attempts` times. Raises the last error if all fail."""
    for attempt in range(1, attempts + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except OperationalError as exc:
            if attempt == attempts:
                raise
            logger.warning("Database not reachable yet (attempt %d/%d): %s",
                           attempt, attempts, exc.orig or exc)
            time.sleep(delay)


def upgrade(engine: Engine) -> None:
    config = Config(str(ALEMBIC_INI))
    config.attributes["configure_logger"] = False  # keep our own logging setup
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, "head")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s [%(name)s] %(message)s")
    settings = get_settings()
    engine = create_engine(settings.database_url(),
                           connect_args={"connect_timeout": settings.database_connect_timeout})
    try:
        logger.info("Connecting to %s:%s/%s as %s", settings.database_host,
                    settings.database_port, settings.database_name, settings.database_user)
        wait_for_database(engine)
        upgrade(engine)
        logger.info("Database schema is up to date")
        return 0
    except OperationalError as exc:
        logger.error("Migration failed: database unreachable: %s", exc.orig or exc)
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
