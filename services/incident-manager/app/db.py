"""Database connection: the SQLAlchemy engine and one session per request.

- The *engine* holds a pool of open connections to PostgreSQL (opening one is slow,
  so they are reused). It is created once, the first time it is needed.
- A *session* is one unit of work: the routes read and change rows through it, and
  everything is saved together by session.commit() (or nothing, if an error happens).
"""

from collections.abc import Iterator
from functools import lru_cache

from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings


def make_engine(settings: Settings) -> Engine:
    engine = create_engine(
        settings.database_url(),
        # Up to 5 connections kept open, plus 5 extra under load. Postgres allows 100 in total.
        pool_size=5,
        max_overflow=5,
        # Wait at most 5 s for a free connection from the pool instead of the default 30 s.
        pool_timeout=5,
        # Check a pooled connection still works before using it (Postgres may have restarted).
        pool_pre_ping=True,
        connect_args={"connect_timeout": settings.database_connect_timeout},
    )
    # One span per SQL query, shown inside the request's trace in Tempo.
    SQLAlchemyInstrumentor().instrument(engine=engine)
    return engine


@lru_cache
def get_engine() -> Engine:
    return make_engine(get_settings())


def get_session() -> Iterator[Session]:
    """FastAPI dependency: a session for one request, always closed afterwards.

    Tests replace this to use their own throwaway database.
    """
    session_factory = sessionmaker(bind=get_engine(), expire_on_commit=False)
    with session_factory() as session:
        yield session


def check_database(session: Session) -> None:
    """Raises an exception if PostgreSQL can't answer a trivial query."""
    session.execute(text("SELECT 1"))
