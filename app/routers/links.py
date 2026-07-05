"""Link endpoints: create, redirect, stats and QR.

The outermost layer. It translates HTTP into service calls and domain results back into
responses, and it owns two HTTP-shaped concerns the service layer must not know about: replaying
an Idempotency-Key response verbatim, and scheduling best-effort click recording as a background
task so the redirect returns immediately.
"""

from __future__ import annotations

import io

import qrcode
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from app import services
from app.database import get_db, get_session
from app.idempotency import LookupResult
from app.repository import SQLiteRepository
from app.schemas import (
    BulkShortenRequest,
    BulkShortenResponse,
    BulkValidationErrorResponse,
    ErrorResponse,
    ShortenRequest,
    ShortenResponse,
    StatsResponse,
)

router = APIRouter()


@router.post(
    "/shorten",
    status_code=201,
    response_model=ShortenResponse,
    tags=["links"],
    summary="Create a short link",
    description=(
        "Creates a new short link and returns its code and short URL. A new code is minted on "
        "every call. Supply an optional `Idempotency-Key` header to make retries safe: the "
        "first response for a key is replayed verbatim on any repeat, and the same key with a "
        "different body returns 422."
    ),
    responses={
        400: {"model": ErrorResponse, "description": "Invalid URL or past expiry"},
        422: {"model": ErrorResponse, "description": "Idempotency-Key reused with a different body"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    },
)
def shorten(
    payload: ShortenRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
) -> Response:
    """Create a short link, honouring Idempotency-Key replay semantics.

    Args:
        payload: Validated request body.
        request: Carries shared state (settings, metrics, idempotency store).
        idempotency_key: Optional client-supplied key enabling safe retries.
        db: Request-scoped database session.

    Returns:
        A ``201`` JSON response, or the verbatim replay of a prior response for a reused key.

    Raises:
        HTTPException: ``422`` if the key is reused with a different body; ``400`` on invalid
            input (raised from the service layer and translated by an exception handler).
    """
    store = request.app.state.idempotency
    settings = request.app.state.settings
    metrics = request.app.state.metrics

    # Canonical hash of the body so a reused key with an identical (if differently ordered) body
    # replays, while a genuinely different body is caught as a client error.
    request_hash = services.build_request_hash(payload.model_dump(mode="json"))

    if idempotency_key is not None:
        result, stored = store.lookup(idempotency_key, request_hash)
        if result is LookupResult.CONFLICT:
            # 422, following the Stripe Idempotency-Key model: surface the client's mistake
            # rather than silently doing the wrong thing.
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key already used with a different request body.",
            )
        if result is LookupResult.REPLAY and stored is not None:
            # Replay the original response exactly — same status, same body — so a retry after a
            # dropped response is a no-op instead of a second link.
            return JSONResponse(status_code=stored.status_code, content=stored.body)

    repo = SQLiteRepository(db)
    code, short_url, expires_at = services.create_short_link(
        repo,
        settings,
        metrics,
        url=payload.url,
        label=payload.label,
        expires_at=payload.expires_at,
    )
    body = jsonable_encoder(
        ShortenResponse(code=code, short_url=short_url, expires_at=expires_at)
    )

    if idempotency_key is not None:
        # Cache after success so a failed creation is retryable rather than a cached error.
        store.save(idempotency_key, request_hash, 201, body)

    return JSONResponse(status_code=201, content=body)


@router.post(
    "/shorten/bulk",
    status_code=201,
    response_model=BulkShortenResponse,
    tags=["links"],
    summary="Create many short links atomically",
    description=(
        "Creates a batch of links all-or-nothing: if any item is invalid, the whole batch is "
        "rejected with 400 and nothing is created. A batch-level `Idempotency-Key` is supported "
        "and is safe precisely because the batch is atomic. Batch size is capped by `MAX_BULK`."
    ),
    responses={
        400: {"model": BulkValidationErrorResponse, "description": "One or more items invalid"},
        413: {"model": ErrorResponse, "description": "Batch exceeds MAX_BULK"},
        422: {"model": ErrorResponse, "description": "Idempotency-Key reused with a different body"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
    },
)
def shorten_bulk(
    payload: BulkShortenRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
) -> Response:
    """Create a batch of short links, honouring the same Idempotency-Key replay as the single route.

    Args:
        payload: Validated batch body.
        request: Carries shared state (settings, metrics, idempotency store).
        idempotency_key: Optional client-supplied key enabling safe retries of the whole batch.
        db: Request-scoped database session.

    Returns:
        A ``201`` JSON response with the created links, or the verbatim replay of a prior batch.

    Raises:
        HTTPException: ``413`` if the batch exceeds ``MAX_BULK``; ``422`` on a key reused with a
            different body. ``400`` (per-item validation) is raised from the service and
            translated by an exception handler.
    """
    settings = request.app.state.settings
    metrics = request.app.state.metrics
    store = request.app.state.idempotency

    if len(payload.items) > settings.max_bulk:
        # 413, not 400: the batch is well-formed, just larger than this deployment will accept in
        # one request — a size limit, not a content error.
        raise HTTPException(
            status_code=413,
            detail=f"Batch too large: {len(payload.items)} items exceeds the limit of "
            f"{settings.max_bulk}.",
        )

    request_hash = services.build_request_hash(payload.model_dump(mode="json"))
    if idempotency_key is not None:
        result, stored = store.lookup(idempotency_key, request_hash)
        if result is LookupResult.CONFLICT:
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key already used with a different request body.",
            )
        if result is LookupResult.REPLAY and stored is not None:
            return JSONResponse(status_code=stored.status_code, content=stored.body)

    created = services.create_short_links_bulk(
        SQLiteRepository(db), settings, metrics, items=payload.items
    )
    body = jsonable_encoder(
        BulkShortenResponse(
            created=[
                ShortenResponse(code=code, short_url=short_url, expires_at=expires_at)
                for code, short_url, expires_at in created
            ]
        )
    )

    if idempotency_key is not None:
        store.save(idempotency_key, request_hash, 201, body)

    return JSONResponse(status_code=201, content=body)


@router.get(
    "/stats/{code}",
    response_model=StatsResponse,
    tags=["links"],
    summary="Click analytics for a code",
    description="Returns totals, an approximate unique-visitor count, a day timeline and top "
    "referrers for a code.",
    responses={404: {"model": ErrorResponse, "description": "Unknown code"}},
)
def stats(code: str, db: Session = Depends(get_db)) -> StatsResponse:
    """Return the analytics payload for a code.

    Args:
        code: The short code to report on.
        db: Request-scoped database session.

    Returns:
        The populated :class:`StatsResponse`.

    Raises:
        HTTPException: ``404`` (via handler) if the code is unknown.
    """
    return services.build_stats(SQLiteRepository(db), code=code)


@router.delete(
    "/{code}",
    status_code=204,
    tags=["links"],
    summary="Deactivate a short link",
    description="Soft-deletes a link: it stops redirecting (future hits get 410) but its stats "
    "are preserved and its code is never reused. Idempotent — deactivating twice is a no-op.",
    responses={
        204: {"description": "Deactivated (or already inactive)"},
        404: {"model": ErrorResponse, "description": "Unknown code"},
    },
)
def deactivate(code: str, db: Session = Depends(get_db)) -> Response:
    """Deactivate a link so it resolves to 410 instead of redirecting.

    Shares the ``/{code}`` path with the redirect but on the DELETE method, so it never shadows
    the catch-all GET. No Idempotency-Key handling: the operation is naturally idempotent.

    Args:
        code: The short code to retire.
        db: Request-scoped database session.

    Returns:
        An empty ``204`` response.

    Raises:
        HTTPException: ``404`` (via handler) if the code is unknown.
    """
    services.deactivate_link(SQLiteRepository(db), code=code)
    # 204 No Content: the deactivation succeeded and there is nothing useful to return; the new
    # state is observable via the link's 410 on redirect and its stats `is_active: false`.
    return Response(status_code=204)


@router.get(
    "/qr/{code}",
    tags=["links"],
    summary="QR code PNG for a short link",
    description="Returns an `image/png` QR encoding the short URL for the code.",
    response_class=Response,
    responses={
        200: {"content": {"image/png": {}}, "description": "PNG QR image"},
        404: {"model": ErrorResponse, "description": "Unknown code"},
    },
)
def qr(code: str, request: Request, db: Session = Depends(get_db)) -> StreamingResponse:
    """Render a QR code for the short URL.

    Args:
        code: The short code to encode.
        request: Carries settings for building the short URL.
        db: Request-scoped database session.

    Returns:
        A streaming PNG response.

    Raises:
        HTTPException: ``404`` if the code does not exist. Expiry is not checked here — a QR of
            an expired link is still a valid artifact; the redirect enforces expiry at use time.
    """
    link = SQLiteRepository(db).get_link_by_code(code)
    if link is None:
        raise HTTPException(status_code=404, detail="Unknown code.")

    settings = request.app.state.settings
    short_url = f"{settings.base_url}/{code}"
    image = qrcode.make(short_url)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return StreamingResponse(buffer, media_type="image/png")


@router.get(
    "/{code}",
    tags=["links"],
    summary="Redirect to the destination",
    description="302 redirect to the stored URL with UTM merge and best-effort click recording. "
    "Registered last so it never shadows the specific routes above.",
    response_class=RedirectResponse,
    responses={
        302: {"description": "Redirect to destination"},
        404: {"model": ErrorResponse, "description": "Unknown code"},
        410: {"model": ErrorResponse, "description": "Expired or deactivated"},
    },
)
def redirect(
    code: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> Response:
    """Resolve a code and redirect, recording the click off the critical path.

    Args:
        code: The short code from the path.
        request: The inbound request; its query is merged into the destination and its headers
            feed click recording.
        background_tasks: Used to schedule the click write after the response is sent.
        db: Request-scoped database session (used only for the fast lookup, not the click write).

    Returns:
        A ``302`` response with ``Location`` set and ``Cache-Control: no-store``.

    Raises:
        HTTPException: ``404``/``410`` (via handlers) for unknown or retired codes.
    """
    settings = request.app.state.settings
    metrics = request.app.state.metrics

    resolved = services.resolve(
        SQLiteRepository(db), code=code, incoming_query=request.url.query
    )

    # Schedule the click write to run after the response is sent, giving it its own session via
    # get_session — the request session is closed by the time this runs. This is what keeps a
    # failing or slow analytics write off the redirect's critical path.
    background_tasks.add_task(
        services.record_click,
        settings,
        metrics,
        get_session,
        link_id=resolved.link_id,
        client_host=request.client.host if request.client else None,
        referrer=request.headers.get("referer"),
        user_agent=request.headers.get("user-agent"),
    )
    metrics.incr_redirects()

    # 302 (not 301): a 301 is cached hard by browsers, so later clicks never reach the server and
    # analytics silently die; 302 keeps every click observable and the destination editable.
    # Cache-Control: no-store stops intermediaries from swallowing clicks the same way.
    response = RedirectResponse(url=resolved.location, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    return response
