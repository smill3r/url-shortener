"""Database engine and session wiring.

Owns the single SQLAlchemy engine and a session factory. Kept deliberately thin: it knows how to
open a connection, nothing about the domain. That separation is what lets the storage engine be
swapped (SQLite → Postgres) by changing only this module and the repository implementation.
"""

from __future__ import annotations

from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import load_settings


class Base(DeclarativeBase):
    """Declarative base for all ORM models.

    A single base per process so that ``Base.metadata.create_all`` sees every table.
    """


_settings = load_settings()

# ``check_same_thread=False`` is required because FastAPI runs sync routes in a threadpool, so a
# connection may be touched from a different thread than the one that created it. This is safe
# here because each request uses its own short-lived session rather than sharing a connection.
_connect_args = (
    {"check_same_thread": False}
    if _settings.database_url.startswith("sqlite")
    else {}
)

engine: Engine = create_engine(
    _settings.database_url,
    connect_args=_connect_args,
    # Surface pool exhaustion / dead connections eagerly rather than handing out stale ones —
    # readiness checks depend on a truthful liveness signal from the pool.
    pool_pre_ping=True,
    # Fail fast when the pool is saturated instead of blocking for the 30s default. A request
    # that cannot get a connection under load should shed with a retryable 503 quickly, not
    # hang — a slow failure is worse than a fast one, and a caller hanging 30s is invisible.
    pool_timeout=_settings.db_pool_timeout,
)


if _settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
        """Apply WAL journaling and a busy timeout to every SQLite connection.

        WAL lets readers proceed while a writer is active — the right fit for a read-heavy
        redirect path over an append-only click log, where the default rollback journal makes
        readers and the writer block each other. The busy timeout makes a writer wait briefly
        for the lock instead of failing instantly with "database is locked", cutting dropped
        clicks under contention. Neither removes the process-wide connection-pool ceiling; that
        is a separate, larger concern handled by moving analytics out of the request process.
        """
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    """Create tables if they do not yet exist.

    Idempotent: safe to call on every startup. A real deployment would use migrations
    (Alembic) so schema changes are versioned and reversible.
    """
    # NEXT: replace create_all with Alembic migrations once the schema starts to evolve;
    # create_all cannot express column changes and silently ignores drift.
    from app import models  # noqa: F401  (import registers tables on Base.metadata)

    Base.metadata.create_all(bind=engine)


def get_session() -> Session:
    """Open a new database session.

    Returns:
        A fresh SQLAlchemy Session. The caller owns its lifecycle (commit/rollback/close);
        background writes use this directly, HTTP routes use the ``get_db`` dependency.
    """
    return SessionLocal()


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped session.

    The session is always closed when the request ends, even on error, so connections are
    returned to the pool promptly rather than leaked under load.

    Yields:
        A session bound to the request; do not use it from a background task, which outlives it.
    """
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
