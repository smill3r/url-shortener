"""Bulk-creation tests: the transactional, all-or-nothing contract.

Each test pins one invariant of ``POST /shorten/bulk`` — that a good batch creates N distinct
links, that one bad item rejects the *whole* batch atomically, that the batch-level
Idempotency-Key replays, and that oversized batches are capped.
"""

from __future__ import annotations

import dataclasses

from fastapi.testclient import TestClient


def test_bulk_ok(client: TestClient) -> None:
    """A batch of N valid items creates N links with N distinct codes."""
    items = [{"url": f"https://example.com/{i}"} for i in range(5)]
    resp = client.post("/shorten/bulk", json={"items": items})
    assert resp.status_code == 201
    created = resp.json()["created"]
    assert len(created) == 5
    assert len({c["code"] for c in created}) == 5
    assert client.get("/metrics").json()["links_created"] == 5


def test_bulk_atomic_on_any_invalid(client: TestClient) -> None:
    """One bad URL rejects the whole batch with 400 and creates nothing (atomicity)."""
    items = [
        {"url": "https://example.com/good"},
        {"url": "javascript:alert(1)"},  # the single poison item.
        {"url": "https://example.com/also-good"},
    ]
    resp = client.post("/shorten/bulk", json={"items": items})
    assert resp.status_code == 400
    # The failure names the offending index so the client can fix exactly that row.
    assert resp.json()["errors"][0]["index"] == 1
    # Nothing was created — the two valid rows did not sneak through.
    assert client.get("/metrics").json()["links_created"] == 0


def test_bulk_idempotency_replays(client: TestClient) -> None:
    """The same key + same batch replays the same codes, creating only one set of links."""
    body = {"items": [{"url": "https://example.com/a"}, {"url": "https://example.com/b"}]}
    headers = {"Idempotency-Key": "batch-1"}
    first = client.post("/shorten/bulk", json=body, headers=headers)
    second = client.post("/shorten/bulk", json=body, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    # Two requests, one batch's worth of links — the retry was a no-op.
    assert client.get("/metrics").json()["links_created"] == 2


def test_bulk_exceeds_cap(client: TestClient) -> None:
    """A batch larger than MAX_BULK is rejected with 413 before any creation."""
    # Shrink the cap for the test rather than posting thousands of items.
    state = client.app.state
    state.settings = dataclasses.replace(state.settings, max_bulk=2)
    items = [{"url": f"https://example.com/{i}"} for i in range(3)]
    resp = client.post("/shorten/bulk", json={"items": items})
    assert resp.status_code == 413
    assert client.get("/metrics").json()["links_created"] == 0
