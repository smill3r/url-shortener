"""Process-local counters exposed at ``/metrics``.

Deliberately just three integers — redirects, errors, links created. Latency percentiles are a
conscious omission: an in-process histogram is real, testable code for zero MVP requirement, and
percentiles are the job of a real metrics backend (Prometheus) in production. Keeping this tiny
is the point.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class MetricsSnapshot:
    """An atomic, point-in-time read of the counters."""

    redirects: int
    errors: int
    links_created: int


class Metrics:
    """Thread-safe monotonic counters.

    Single-process only, like the rest of the in-memory state: each worker would keep its own
    tally. In production these become labelled Prometheus counters scraped per instance.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._redirects = 0
        self._errors = 0
        self._links_created = 0

    def incr_redirects(self) -> None:
        """Count one successful redirect."""
        with self._lock:
            self._redirects += 1

    def incr_errors(self) -> None:
        """Count one server-side error (5xx or a swallowed background failure)."""
        with self._lock:
            self._errors += 1

    def incr_links_created(self, count: int = 1) -> None:
        """Count newly minted links (replays do not count — no link was created).

        Args:
            count: How many links were created; a bulk create bumps by the batch size in one
                call so the counter reflects links, not requests.
        """
        with self._lock:
            self._links_created += count

    def snapshot(self) -> MetricsSnapshot:
        """Read all counters under one lock so the numbers are mutually consistent.

        Returns:
            A :class:`MetricsSnapshot` of the current values.
        """
        with self._lock:
            return MetricsSnapshot(
                redirects=self._redirects,
                errors=self._errors,
                links_created=self._links_created,
            )
