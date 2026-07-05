"""Error-path tests: input the service must reject.

Pins that a bad target URL is a 400 (a semantic rejection) rather than leaking through as a
successful creation or a generic 500.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",  # dangerous scheme — would make us an open redirector.
        "ftp://example.com/file",  # non-http(s) scheme.
        "not-a-url",  # not a URL at all.
    ],
)
def test_shorten_invalid_url(client: TestClient, bad_url: str) -> None:
    """A non-http(s) or malformed URL is rejected with 400, never stored."""
    resp = client.post("/shorten", json={"url": bad_url})
    assert resp.status_code == 400
