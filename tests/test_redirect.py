"""Redirect and analytics tests, including the chaos regression guard.

The redirect is the critical path, so these tests pin its status, headers and — most
importantly — that it stays green when the analytics subsystem is made to fail.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import database
from app.database import Base
from app.main import create_app
from app.repository import SQLiteRepository

_URL = "https://example.com/page?a=1"


def _create(client: TestClient, url: str = _URL) -> str:
    """Create a link and return its code (test helper)."""
    return client.post("/shorten", json={"url": url}).json()["code"]


def test_redirect_ok(client: TestClient) -> None:
    """A known code returns 302 with the correct Location and Cache-Control: no-store."""
    code = _create(client)
    resp = client.get(f"/{code}", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == _URL
    # no-store keeps every click observable — a cached redirect would silently kill analytics.
    assert resp.headers["cache-control"] == "no-store"


def test_redirect_unknown(client: TestClient) -> None:
    """An unknown code returns 404 (it never existed)."""
    resp = client.get("/doesnotexist", follow_redirects=False)
    assert resp.status_code == 404


def test_redirect_expired(client: TestClient) -> None:
    """A link past its expiry returns 410 (existed, now retired) — not 404."""
    # Insert directly with a past expiry: the create endpoint rejects past expiries by design,
    # so we reach past it to construct the expired state this test needs.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    session = database.get_session()
    try:
        SQLiteRepository(session).create_link(
            code="expired",
            original_url=_URL,
            label=None,
            created_at=now - timedelta(days=2),
            expires_at=now - timedelta(days=1),
        )
    finally:
        session.close()
    resp = client.get("/expired", follow_redirects=False)
    assert resp.status_code == 410


def test_deactivate_makes_redirect_gone(client: TestClient) -> None:
    """After DELETE, the code stops redirecting (410) while its stats survive (soft delete)."""
    code = _create(client)
    assert client.get(f"/{code}", follow_redirects=False).status_code == 302

    assert client.delete(f"/{code}").status_code == 204
    assert client.get(f"/{code}", follow_redirects=False).status_code == 410
    # Soft, not hard: the row and its analytics remain, now flagged inactive.
    stats = client.get(f"/stats/{code}").json()
    assert stats["is_active"] is False


def test_deactivate_is_idempotent(client: TestClient) -> None:
    """Deactivating twice is a no-op with the same 204 — no key machinery needed."""
    code = _create(client)
    assert client.delete(f"/{code}").status_code == 204
    assert client.delete(f"/{code}").status_code == 204


def test_deactivate_unknown_is_404(client: TestClient) -> None:
    """Deactivating a code that never existed is 404, not a silent success."""
    assert client.delete("/doesnotexist").status_code == 404


def test_stats_counts_clicks(client: TestClient) -> None:
    """Two redirects produce total_clicks == 2 (background click writes land before stats)."""
    code = _create(client)
    client.get(f"/{code}", follow_redirects=False)
    client.get(f"/{code}", follow_redirects=False)
    stats = client.get(f"/stats/{code}").json()
    assert stats["total_clicks"] == 2


def test_redirect_survives_chaos(monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect stays 302 even when analytics is forced to fail 100% of the time.

    Regression guard against coupling analytics back into the response path: because click
    recording runs as a post-response background task, forcing it to fail must not touch the
    redirect. A naive synchronous implementation that wrote the click inline would 500 here and
    fail this test — which is exactly the coupling it exists to prevent.
    """
    monkeypatch.setenv("CHAOS_ANALYTICS_ERROR_RATE", "1.0")
    Base.metadata.drop_all(bind=database.engine)
    Base.metadata.create_all(bind=database.engine)
    client = TestClient(create_app())  # built after the env change so it picks up the toggle.

    code = _create(client)
    resp = client.get(f"/{code}", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == _URL
