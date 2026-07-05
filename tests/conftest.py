"""Shared test fixtures.

Points the app at a throwaway SQLite file (set before any app import so the engine binds to it)
and rebuilds the schema per test, giving each test full isolation without the cost of a real
database. A fresh app is constructed per test so in-memory state — metrics, idempotency store,
rate limiter — never leaks between cases.
"""

from __future__ import annotations

import os
import tempfile

# Must run before importing anything under `app`, because app.database binds its engine to
# DATABASE_URL at import time. A file (not :memory:) so the engine's connection pool and the
# background-task session see the same database.
_TMP_DB = os.path.join(tempfile.gettempdir(), "shortener_test.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
# A fixed salt keeps hashed-IP assertions deterministic across the suite.
os.environ.setdefault("IP_HASH_SALT", "test-salt")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import database  # noqa: E402
from app.database import Base  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture()
def client() -> TestClient:
    """Yield a TestClient over a fresh app with an empty database.

    Drops and recreates all tables so no click or link survives from a prior test, and builds a
    new app so counters and the idempotency store start empty.

    Returns:
        A configured :class:`TestClient`.
    """
    Base.metadata.drop_all(bind=database.engine)
    Base.metadata.create_all(bind=database.engine)
    return TestClient(create_app())
