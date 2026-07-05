"""Process configuration, sourced entirely from the environment.

Centralising settings here keeps the twelve-factor promise that behaviour is configured by the
deployment, not by editing code — and it gives the chaos toggles, the privacy salt and the rate
limits a single, documented home. Values are read once at import time because they are process
lifetime constants, not per-request state.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _get_float(name: str, default: float) -> float:
    """Read a float env var, falling back to a default if unset or unparseable.

    A malformed chaos rate should not crash startup; a service that refuses to boot because an
    operator fat-fingered an experiment value is itself a reliability regression.

    Args:
        name: Environment variable name.
        default: Value to use when the variable is absent or not a valid float.

    Returns:
        The parsed float, or ``default`` on any parse failure.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _get_int(name: str, default: int) -> int:
    """Read an integer env var, falling back to a default if unset or unparseable.

    Args:
        name: Environment variable name.
        default: Value to use when the variable is absent or not a valid int.

    Returns:
        The parsed int, or ``default`` on any parse failure.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of process configuration.

    Frozen because these are lifetime constants: mutating configuration mid-flight would make
    the system's behaviour depend on request timing, which is exactly the kind of hidden state a
    chaos-tested service should avoid.

    Attributes:
        base_url: Public origin used to build ``short_url`` values in responses.
        database_url: SQLAlchemy URL; a file-backed SQLite DB by default so links survive
            restarts (the core promise a shortener makes).
        db_pool_timeout: Seconds a request waits for a pooled connection before failing fast
            with a retryable ``503`` rather than hanging.
        idempotency_ttl_seconds: How long a cached Idempotency-Key response is replayable.
        rate_limit_per_minute: Max requests per client IP per rolling minute before ``429``.
        max_bulk: Largest batch a single ``POST /shorten/bulk`` may create; a bound on how much
            work one request can pin to a worker thread.
        ip_hash_salt: Secret mixed into the IP hash so stored click data is pseudonymous.
        chaos_analytics_error_rate: Probability [0,1] that click recording is made to fail.
        chaos_analytics_latency_ms: Artificial delay injected into click recording.
    """

    base_url: str
    database_url: str
    db_pool_timeout: int
    idempotency_ttl_seconds: int
    rate_limit_per_minute: int
    max_bulk: int
    ip_hash_salt: str
    chaos_analytics_error_rate: float
    chaos_analytics_latency_ms: int


def load_settings() -> Settings:
    """Build a Settings snapshot from the current environment.

    Returns:
        A frozen Settings instance reflecting the environment at call time.
    """
    return Settings(
        base_url=os.getenv("BASE_URL", "http://localhost:8000").rstrip("/"),
        database_url=os.getenv("DATABASE_URL", "sqlite:///./shortener.db"),
        # 10s, not the 30s default: long enough to ride out a brief spike, short enough that a
        # saturated pool sheds load fast and observably instead of hanging the caller.
        db_pool_timeout=_get_int("DB_POOL_TIMEOUT", 10),
        # 24 h default: long enough to cover any realistic client retry window, short enough
        # that the in-memory store cannot grow without bound between restarts.
        idempotency_ttl_seconds=_get_int("IDEMPOTENCY_TTL", 24 * 60 * 60),
        rate_limit_per_minute=_get_int("RATE_LIMIT_PER_MINUTE", 60),
        # Capped low on purpose: sync routes run in a bounded threadpool, so an unbounded batch
        # would let one request monopolise a worker. A larger ceiling is a scale-up concern that
        # belongs with a cost-weighted rate limiter, not a bare request count.
        max_bulk=_get_int("MAX_BULK", 100),
        # A default salt keeps the app runnable out of the box, but a real deployment must set
        # its own: a known salt lets an attacker who obtains the DB re-identify IPs by
        # brute-forcing the small IPv4 space. Documented as a required production override.
        ip_hash_salt=os.getenv("IP_HASH_SALT", "dev-only-insecure-salt"),
        chaos_analytics_error_rate=_get_float("CHAOS_ANALYTICS_ERROR_RATE", 0.0),
        chaos_analytics_latency_ms=_get_int("CHAOS_ANALYTICS_LATENCY_MS", 0),
    )


# Reserved words that must never be handed out as codes: they collide with real routes. The
# generator rejects them (collision odds are astronomically low, but the exclusion is two lines
# and removes the entire bug class), and route ordering registers these paths before the
# catch-all so an existing code can never shadow them.
RESERVED_CODES: frozenset[str] = frozenset(
    {
        "shorten",
        "stats",
        "qr",
        "health",
        "ready",
        "metrics",
        "docs",
        "redoc",
        "openapi.json",
    }
)
