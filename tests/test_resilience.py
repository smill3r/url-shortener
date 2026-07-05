"""Resilience tests: fail-fast on pool exhaustion and 5xx observability.

These pin the two behaviours added after battle-testing revealed that a saturated connection
pool hung for 30s and that critical-path 5xx were invisible in /metrics.
"""

from __future__ import annotations

import sqlalchemy.exc
from fastapi.testclient import TestClient

from app.database import get_db


def _raise_pool_timeout():
    """Dependency override that simulates an exhausted connection pool."""
    raise sqlalchemy.exc.TimeoutError("QueuePool limit of size 5 overflow 10 reached")


def test_pool_exhaustion_returns_503(client: TestClient) -> None:
    """A connection-pool timeout fails fast as a retryable 503, not a hang or a bare 500."""
    client.app.dependency_overrides[get_db] = _raise_pool_timeout
    resp = client.get("/anycode", follow_redirects=False)
    assert resp.status_code == 503


def test_server_errors_counted_in_metrics(client: TestClient) -> None:
    """Critical-path 5xx increment the /metrics errors counter (the observability contract)."""
    client.app.dependency_overrides[get_db] = _raise_pool_timeout
    before = client.get("/metrics").json()["errors"]
    client.get("/anothercode", follow_redirects=False)  # -> 503
    after = client.get("/metrics").json()["errors"]
    assert after == before + 1
