"""Creation tests: the 201 contract and the Idempotency-Key model.

Each test pins one invariant of ``POST /shorten`` — the response shape, the new-code-per-call
default, and the two halves of the Idempotency-Key contract (replay vs conflict).
"""

from __future__ import annotations

from fastapi.testclient import TestClient

_URL = "https://example.com/page?a=1"


def test_shorten_ok(client: TestClient) -> None:
    """A valid POST returns 201 with a 7-char code and a short URL built from BASE_URL."""
    resp = client.post("/shorten", json={"url": _URL, "label": "home"})
    assert resp.status_code == 201
    body = resp.json()
    assert len(body["code"]) == 7
    assert body["short_url"].endswith("/" + body["code"])


def test_default_creates_new(client: TestClient) -> None:
    """The same URL posted twice with no key yields two distinct codes (independent links)."""
    first = client.post("/shorten", json={"url": _URL})
    second = client.post("/shorten", json={"url": _URL})
    assert first.status_code == second.status_code == 201
    assert first.json()["code"] != second.json()["code"]


def test_idempotency_key_replays(client: TestClient) -> None:
    """The same key + same body replays the original code and status, creating only one link."""
    headers = {"Idempotency-Key": "demo-1"}
    first = client.post("/shorten", json={"url": _URL}, headers=headers)
    second = client.post("/shorten", json={"url": _URL}, headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json()["code"] == second.json()["code"]
    # Exactly one link was minted despite two requests — the retry was a no-op.
    assert client.get("/metrics").json()["links_created"] == 1


def test_idempotency_key_conflict(client: TestClient) -> None:
    """The same key with a different body is a client bug, surfaced as 422."""
    headers = {"Idempotency-Key": "demo-1"}
    client.post("/shorten", json={"url": _URL}, headers=headers)
    conflict = client.post(
        "/shorten", json={"url": "https://example.com/other"}, headers=headers
    )
    assert conflict.status_code == 422
