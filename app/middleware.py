"""Cross-cutting HTTP concerns: request-id logging and per-IP rate limiting.

Everything here wraps the request/response lifecycle, which is exactly why the chaos fault
injection is *not* here — that fault lives in a background task that runs after the response,
beyond any middleware's reach. What does belong here is observability (a correlation id on every
log line) and cheap abuse protection (an in-memory token of requests per IP per minute).
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections import defaultdict, deque
from contextvars import ContextVar

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

# Correlation id for the in-flight request, readable from anywhere (including service logs)
# without threading it through every call signature.
request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")


class JsonLogFormatter(logging.Formatter):
    """Render log records as single-line JSON with the request id attached.

    Structured logs are machine-parseable, which is what makes them useful under the failure
    conditions this service is built to be observed through; the request id ties a redirect, its
    background click write and any error together across log lines.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_ctx.get(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def configure_logging() -> None:
    """Install the JSON formatter on the root logger, once.

    Idempotent so repeated app construction (e.g. across tests) does not stack handlers and
    duplicate every line.
    """
    root = logging.getLogger()
    if any(getattr(h, "_shortener_json", False) for h in root.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    handler._shortener_json = True  # type: ignore[attr-defined]  # marker to avoid re-adding
    root.addHandler(handler)
    root.setLevel(logging.INFO)


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Assign a request id, expose it to logs, and emit one access log per request."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        # Honour an inbound correlation id if a proxy set one; otherwise mint one so every
        # request is traceable end to end.
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        token = request_id_ctx.set(request_id)
        started = time.monotonic()
        metrics = request.app.state.metrics
        try:
            try:
                response = await call_next(request)
            except Exception:
                # An unhandled error propagates to the framework's 500 handler as a raised
                # exception, never returning here as a response — so count it now or it stays
                # invisible in /metrics. Then re-raise untouched.
                metrics.incr_errors()
                raise
            # Log while the contextvar is still set: this line is the anchor other log lines
            # (service warnings, dropped-click reports) correlate against, so it must carry the
            # same request id they do.
            elapsed_ms = (time.monotonic() - started) * 1000.0
            logging.getLogger("shortener.access").info(
                "%s %s -> %s (%.1fms)",
                request.method,
                request.url.path,
                response.status_code,
                elapsed_ms,
            )
            # Count handled server errors too (e.g. a 503 from pool exhaustion): they arrive as
            # responses rather than exceptions, but they are still failures the operator must see.
            if response.status_code >= 500:
                metrics.incr_errors()
        finally:
            request_id_ctx.reset(token)
        response.headers["X-Request-ID"] = request_id
        return response


class RateLimiter:
    """A single-process sliding-window limiter keyed by client IP.

    Keeps, per IP, the timestamps of recent requests and rejects once they exceed the limit
    within the trailing window. Single-process only — each worker would keep its own tally.

    NEXT: move to Redis (e.g. a sorted set or token bucket) so the limit is shared across
    workers; the in-memory map is correct only for the one-process MVP deployment.
    """

    def __init__(self, max_per_minute: int) -> None:
        """Configure the limiter.

        Args:
            max_per_minute: Maximum allowed requests per IP within a rolling 60s window.
        """
        self._max = max_per_minute
        self._window = 60.0
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, client_ip: str) -> bool:
        """Record a request from an IP and report whether it is within the limit.

        Args:
            client_ip: The requester's IP address.

        Returns:
            ``True`` if the request is allowed, ``False`` if it should be rejected with ``429``.
        """
        now = time.monotonic()
        with self._lock:
            hits = self._hits[client_ip]
            # Evict timestamps older than the window so the deque stays bounded and the count
            # reflects only the trailing minute.
            cutoff = now - self._window
            while hits and hits[0] < cutoff:
                hits.popleft()
            if len(hits) >= self._max:
                return False
            hits.append(now)
            return True


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Reject abusive clients with ``429`` before they reach a handler.

    Operational probes and the docs are exempt: rate-limiting a liveness check would let load
    from real traffic mask the health signal an operator relies on.
    """

    _EXEMPT_PREFIXES = ("/health", "/ready", "/metrics", "/docs", "/redoc", "/openapi.json")

    def __init__(self, app, limiter: RateLimiter) -> None:
        super().__init__(app)
        self._limiter = limiter

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        if request.url.path.startswith(self._EXEMPT_PREFIXES):
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        if not self._limiter.allow(client_ip):
            # 429 with a short body; a production limiter would also set Retry-After.
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Try again shortly."},
            )
        return await call_next(request)


__all__ = [
    "RequestContextMiddleware",
    "RateLimitMiddleware",
    "RateLimiter",
    "configure_logging",
    "request_id_ctx",
]
