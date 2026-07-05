"""In-memory Idempotency-Key store with a TTL.

Implements safe retries for ``POST /shorten`` following the Stripe model: the first request
under a key is processed and its response cached; a later request with the same key replays that
exact response instead of creating a second link, and the same key with a *different* body is a
client bug surfaced as ``422``. This makes creation safe under precisely the dropped-response
retries that chaos engineering induces.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum, auto


@dataclass(frozen=True)
class StoredResponse:
    """A cached response for one idempotency key.

    Attributes:
        request_hash: Hash of the originating request body, used to detect mismatched reuse.
        status_code: The original response status, replayed verbatim (including ``201``).
        body: The original response body as a JSON-serialisable dict.
        created_at: Monotonic insertion time, for TTL expiry.
    """

    request_hash: str
    status_code: int
    body: dict
    created_at: float


class LookupResult(Enum):
    """Outcome of consulting the store for a key + request hash."""

    MISS = auto()  # first time we've seen this key → process normally.
    REPLAY = auto()  # same key, same body → replay the stored response.
    CONFLICT = auto()  # same key, different body → 422, a client mistake.


class IdempotencyStore:
    """Process-local cache of responses keyed by Idempotency-Key.

    Single-process only, by design: the map lives in one worker's heap. Correct for the MVP's
    one-process deployment, wrong the moment ``uvicorn --workers N`` gives each worker its own
    copy.

    NEXT: back this with Redis so the store is shared across workers and survives restarts; the
    interface (lookup / save) is deliberately narrow so that swap touches only this module.
    NEXT: handle the IETF Idempotency-Key ``409`` "request still in flight" case. It is skipped
    here because single-process, sub-millisecond writes make the concurrent-retry window
    negligible; a distributed store must instead reserve the key before processing.
    """

    def __init__(self, ttl_seconds: int) -> None:
        """Create an empty store.

        Args:
            ttl_seconds: How long a cached response remains replayable before it is evicted.
        """
        self._ttl = ttl_seconds
        self._entries: dict[str, StoredResponse] = {}
        # A lock because sync FastAPI routes execute in a threadpool: two retries of the same
        # key can land on different threads concurrently.
        self._lock = threading.Lock()

    def lookup(self, key: str, request_hash: str) -> tuple[LookupResult, StoredResponse | None]:
        """Classify a request against the store.

        Args:
            key: The client-supplied Idempotency-Key.
            request_hash: Hash of the current request body.

        Returns:
            A pair of (:class:`LookupResult`, stored response or ``None``). ``REPLAY`` carries
            the response to return; ``MISS`` and ``CONFLICT`` carry ``None``.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return LookupResult.MISS, None
            # Lazily expire on read: a store that only ever grows is a slow leak, and there is no
            # value in replaying a response older than the retry window it exists to cover.
            if time.monotonic() - entry.created_at > self._ttl:
                del self._entries[key]
                return LookupResult.MISS, None
            if entry.request_hash != request_hash:
                return LookupResult.CONFLICT, None
            return LookupResult.REPLAY, entry

    def save(self, key: str, request_hash: str, status_code: int, body: dict) -> None:
        """Cache the first response for a key.

        Args:
            key: The client-supplied Idempotency-Key.
            request_hash: Hash of the request body that produced this response.
            status_code: Response status to replay on future retries.
            body: Response body to replay on future retries.
        """
        with self._lock:
            self._entries[key] = StoredResponse(
                request_hash=request_hash,
                status_code=status_code,
                body=body,
                created_at=time.monotonic(),
            )
