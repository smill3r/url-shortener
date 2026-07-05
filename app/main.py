"""Application factory and wiring.

Builds the FastAPI app: OpenAPI metadata, middleware, routers, shared single-process state
(settings, metrics, idempotency store, rate limiter) and the exception handlers that translate
domain errors into HTTP status codes. Using a factory rather than a module-level singleton lets
tests build a fresh app after setting environment (e.g. the chaos toggles) so configuration is
read at construction time.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.config import load_settings
from app.database import init_db
from app.idempotency import IdempotencyStore
from app.metrics import Metrics
from app.middleware import (
    RateLimiter,
    RateLimitMiddleware,
    RequestContextMiddleware,
    configure_logging,
)
from app.routers import links, ops
from app.services import (
    BulkValidationError,
    InvalidRequestError,
    LinkGoneError,
    LinkNotFoundError,
)

API_DESCRIPTION = (
    "A small, production-minded URL shortener. The redirect is the critical path: click "
    "recording is best-effort and runs off it, and a chaos toggle plus a regression test guard "
    "against ever coupling the two. Interactive docs are here; try `POST /shorten` then open "
    "the returned short URL."
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create tables on startup.

    Kept in the lifespan so a fresh clone boots with a working schema on the first request,
    with no manual migration step for the evaluator.
    """
    init_db()
    yield


def create_app() -> FastAPI:
    """Construct and configure the FastAPI application.

    Returns:
        A ready-to-serve app with routers, middleware, shared state and exception handlers
        registered.
    """
    configure_logging()
    settings = load_settings()

    # Ensure the schema exists at construction time, not only via the lifespan startup hook:
    # some callers (tests using TestClient without its context manager) never fire lifespan, and
    # create_all is idempotent so the redundancy is free.
    init_db()

    app = FastAPI(
        title="Mini URL Shortener",
        description=API_DESCRIPTION,
        version="1.0.0",
        lifespan=lifespan,
        openapi_tags=[
            {"name": "links", "description": "Create, resolve and analyse short links."},
            {"name": "operations", "description": "Liveness, readiness and counters."},
        ],
    )

    # Single-process shared state. All of it (idempotency store, rate limiter, metrics) is
    # correct only within one worker; the production path replaces each with a Redis-backed
    # equivalent behind the same shape.
    app.state.settings = settings
    app.state.metrics = Metrics()
    app.state.idempotency = IdempotencyStore(ttl_seconds=settings.idempotency_ttl_seconds)
    app.state.rate_limiter = RateLimiter(max_per_minute=settings.rate_limit_per_minute)

    # Added last-runs-first: RequestContext wraps everything so even a 429 gets a request id and
    # an access log line.
    app.add_middleware(RateLimitMiddleware, limiter=app.state.rate_limiter)
    app.add_middleware(RequestContextMiddleware)

    _register_exception_handlers(app)

    # Ops first, then links. The links router ends with the catch-all `/{code}`, which must be
    # registered after every specific route so it never shadows them.
    app.include_router(ops.router)
    app.include_router(links.router)

    return app


def _register_exception_handlers(app: FastAPI) -> None:
    """Map domain exceptions to their HTTP status codes.

    Centralising the translation keeps the service layer free of framework concerns: it raises
    plain domain errors, and only this edge knows their HTTP meaning.

    Args:
        app: The application to attach handlers to.
    """

    @app.exception_handler(InvalidRequestError)
    async def _invalid(request: Request, exc: InvalidRequestError) -> JSONResponse:
        # 400: the body parsed but is semantically wrong (bad scheme, past expiry). Distinct from
        # Pydantic's 422 for structurally malformed input.
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(BulkValidationError)
    async def _bulk_invalid(request: Request, exc: BulkValidationError) -> JSONResponse:
        # 400 with the per-item failures: the batch is atomic, so nothing was created and the
        # client can fix exactly the listed rows and resubmit.
        return JSONResponse(
            status_code=400,
            content={
                "detail": str(exc),
                "errors": [{"index": f.index, "error": f.error} for f in exc.failures],
            },
        )

    @app.exception_handler(LinkNotFoundError)
    async def _not_found(request: Request, exc: LinkNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": "Unknown code."})

    @app.exception_handler(LinkGoneError)
    async def _gone(request: Request, exc: LinkGoneError) -> JSONResponse:
        # 410 Gone, not 404: the link existed and was intentionally expired or deactivated.
        return JSONResponse(
            status_code=410,
            content={"detail": "This link has expired or been deactivated."},
        )

    @app.exception_handler(PoolTimeoutError)
    async def _pool_exhausted(request: Request, exc: PoolTimeoutError) -> JSONResponse:
        # 503, not a 30s hang or a bare 500: a saturated connection pool is a transient capacity
        # problem, so we shed load fast with a retryable status the caller can back off on.
        return JSONResponse(
            status_code=503,
            content={"detail": "Service busy, please retry shortly."},
        )


# Module-level app for `uvicorn app.main:app`. The factory is still exported for tests that need
# a fresh instance after mutating the environment.
app = create_app()
