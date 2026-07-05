"""Operational endpoints: liveness, readiness and counters.

These exist because a service without observability is a black box, and for a chaos-oriented
role the ability to see health and basic throughput is core, not decoration. Liveness and
readiness are kept distinct on purpose: liveness answers "is the process up?", readiness answers
"can it actually serve?", and conflating them makes orchestrators restart a process that is
merely waiting on a dependency.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.repository import SQLiteRepository
from app.schemas import HealthResponse, MetricsResponse, ReadyResponse

router = APIRouter(tags=["operations"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Liveness probe",
    description="Returns 200 while the process is alive. Does not touch the database.",
)
def health() -> HealthResponse:
    """Report process liveness.

    Intentionally does no I/O: a liveness probe that depends on the database would cause
    orchestrators to kill a healthy process during a transient DB blip.

    Returns:
        A constant ``{"status": "ok"}``.
    """
    return HealthResponse(status="ok")


@router.get(
    "/ready",
    response_model=ReadyResponse,
    summary="Readiness probe",
    description="Returns 200 if the database answers, 503 otherwise.",
    responses={503: {"description": "Database unavailable"}},
)
def ready(response: Response, db: Session = Depends(get_db)) -> ReadyResponse:
    """Report whether the service can actually serve traffic.

    Args:
        response: Used to set a ``503`` status when the DB does not answer.
        db: Request-scoped session used for a trivial connectivity check.

    Returns:
        ``200`` with a database marker when healthy; a ``503`` body when the DB is unreachable.
    """
    if SQLiteRepository(db).ping():
        return ReadyResponse(status="ready", database="ok")
    # 503 (not 500): the process is fine, its dependency is not — a distinction that lets a load
    # balancer route away without treating this as a crash.
    response.status_code = 503
    return ReadyResponse(status="not-ready", database="down")


@router.get(
    "/metrics",
    response_model=MetricsResponse,
    summary="Basic counters",
    description="Flat JSON counters (redirects, errors, links created). No latency percentiles "
    "by design — that is a metrics backend's job.",
)
def metrics(request: Request) -> MetricsResponse:
    """Expose the process-local counters.

    Args:
        request: Carries the shared metrics registry on ``app.state``.

    Returns:
        A snapshot of the three counters.
    """
    snap = request.app.state.metrics.snapshot()
    return MetricsResponse(
        redirects=snap.redirects,
        errors=snap.errors,
        links_created=snap.links_created,
    )
