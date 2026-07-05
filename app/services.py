"""Domain logic: create, resolve, record and summarise.

This is the heart of the service and the layer that must never leak framework concerns inward:
it raises plain domain exceptions (translated to HTTP status by the routers) and speaks only to
the :class:`Repository` interface. The chaos fault-injection hook lives here, inside
``record_click`` — not in middleware — because the fault it simulates occurs in a
``BackgroundTask`` that runs *after* the response, which middleware cannot reach.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import HttpUrl, TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.codec import generate_code
from app.config import Settings
from app.metrics import Metrics
from app.repository import DuplicateCodeError, NewLink, Repository, SQLiteRepository
from app.schemas import ClicksByDay, ShortenRequest, StatsResponse, TopReferrer

logger = logging.getLogger("shortener.services")

# Reused adapter: validates that a string is a well-formed http/https URL. HttpUrl rejects
# javascript:, data: and file: schemes, which is what stops the shortener being abused as an
# open redirector for phishing.
_URL_ADAPTER = TypeAdapter(HttpUrl)

# A tiny, fixed retry budget for code-collision. With a ~3.5e12 keyspace even a handful of
# retries makes exhaustion effectively impossible at MVP volumes; the cap exists so a pathology
# (e.g. a near-full namespace) fails loudly instead of looping forever.
_MAX_CODE_ATTEMPTS = 5


class ServiceError(Exception):
    """Base class for domain errors that map to specific HTTP responses."""


class InvalidRequestError(ServiceError):
    """The request is well-formed JSON but semantically invalid (→ ``400``)."""


class LinkNotFoundError(ServiceError):
    """No link exists for the given code (→ ``404``)."""


class LinkGoneError(ServiceError):
    """The link exists but is expired or deactivated (→ ``410``)."""


@dataclass(frozen=True)
class BulkItemFailure:
    """One item's validation failure within a batch.

    Attributes:
        index: Zero-based position of the failing item in the request.
        error: Human-readable reason, reusing the single-item validation messages.
    """

    index: int
    error: str


class BulkValidationError(ServiceError):
    """One or more items in a batch failed validation (→ ``400``); nothing was created.

    Carries the per-item failures so the client can fix exactly the offending rows and resubmit.
    """

    def __init__(self, failures: list[BulkItemFailure]) -> None:
        self.failures = failures
        super().__init__(f"{len(failures)} item(s) failed validation; nothing was created.")


@dataclass(frozen=True)
class ResolvedLink:
    """Result of resolving a code to a redirect target.

    Attributes:
        link_id: FK of the resolved link, for best-effort click recording.
        location: The final ``Location`` value, after UTM merge.
    """

    link_id: int
    location: str


def _utcnow_naive() -> datetime:
    """Return the current UTC time as a naive datetime.

    Timestamps are stored naive-UTC throughout so comparisons never mix aware and naive values;
    ``utcnow()`` is avoided because it is deprecated and ambiguous about its timezone intent.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_naive_utc(value: datetime | None) -> datetime | None:
    """Coerce an incoming datetime to naive UTC for storage.

    Aware inputs are converted to UTC; naive inputs are assumed to already be UTC. This keeps a
    single, unambiguous representation in the database.

    Args:
        value: An optional datetime, possibly timezone-aware.

    Returns:
        The equivalent naive-UTC datetime, or ``None``.
    """
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def hash_ip(ip: str, salt: str) -> str:
    """Pseudonymise a client IP for storage.

    Args:
        ip: The raw client IP address.
        salt: Process secret mixed in so the hash cannot be reversed by rainbow tables.

    Returns:
        The first 16 hex chars of ``sha256(ip + salt)``.
    """
    # IP is hashed, not stored raw: an IP is personal data (GDPR) and we only need approximate
    # uniqueness, not identity. This is pseudonymisation and minimisation, not anonymisation —
    # the truncation shrinks the re-identification surface, it does not claim exemption.
    digest = hashlib.sha256(f"{ip}{salt}".encode("utf-8")).hexdigest()
    return digest[:16]


def _validate_url(url: str) -> None:
    """Reject non-http(s) or malformed URLs with a domain error.

    Args:
        url: The candidate destination URL.

    Raises:
        InvalidRequestError: if the URL is malformed or uses a disallowed scheme.
    """
    try:
        _URL_ADAPTER.validate_python(url)
    except ValidationError as exc:
        # Translated to 400 by the router. We validate but discard the parsed value: the parsed
        # form is canonicalised (e.g. a trailing slash is added), and storing that would break
        # the verbatim-URL contract.
        raise InvalidRequestError("URL must be a valid http or https URL.") from exc


def merge_utm(stored_url: str, incoming_query: str) -> str:
    """Merge click-time query params onto the stored URL's params.

    The stored URL's parameters are the base; params arriving on the short link win on conflict.
    This lets UTMs be attached at click time without recreating the link. When no params arrive,
    the stored URL is returned untouched — preserving it verbatim, fragment and all.

    Args:
        stored_url: The link's original destination.
        incoming_query: The raw query string from the inbound short-link request.

    Returns:
        The destination URL to redirect to.
    """
    if not incoming_query:
        # No merge needed: return the URL exactly as stored. Rebuilding it here would risk
        # re-encoding or reordering and thus subtly changing the destination.
        return stored_url

    parts = urlsplit(stored_url)
    merged: dict[str, str] = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        merged[key] = value
    for key, value in parse_qsl(incoming_query, keep_blank_values=True):
        merged[key] = value  # incoming overrides the stored value on conflict.

    new_query = urlencode(merged)
    # Fragment is preserved deliberately: dropping it would send the visitor to a different place
    # than the creator intended, which is a changed destination, i.e. a bug.
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _validate_and_prepare_expiry(url: str, expires_at: datetime | None) -> datetime | None:
    """Validate one item's URL and expiry, returning storage-ready naive-UTC expiry.

    Shared by the single and bulk create paths so both reject the same inputs with the same
    messages — a divergence there would be a silent contract mismatch between the two endpoints.

    Args:
        url: Candidate destination URL.
        expires_at: Optional expiry to validate and normalise.

    Returns:
        The naive-UTC expiry ready for storage, or ``None``.

    Raises:
        InvalidRequestError: on a bad URL scheme or an expiry already in the past.
    """
    _validate_url(url)
    expires_naive = _to_naive_utc(expires_at)
    if expires_naive is not None and expires_naive <= _utcnow_naive():
        # Reject rather than mint a link that is born expired: a link that can never redirect is
        # a client error worth surfacing immediately.
        raise InvalidRequestError("expires_at must be in the future.")
    return expires_naive


def _distinct_codes(count: int) -> list[str]:
    """Generate ``count`` codes guaranteed unique within the returned set.

    De-duplicating here removes the one collision source a single atomic insert cannot retry
    away — two identical codes in the same batch would fail the UNIQUE constraint deterministically
    — leaving only the astronomically rare clash with an existing row for the batch-level retry.

    Args:
        count: How many distinct codes to produce.

    Returns:
        A list of ``count`` distinct base62 codes.
    """
    codes: set[str] = set()
    while len(codes) < count:
        codes.add(generate_code())
    return list(codes)


def create_short_link(
    repo: Repository,
    settings: Settings,
    metrics: Metrics,
    *,
    url: str,
    label: str | None,
    expires_at: datetime | None,
) -> tuple[str, str, datetime | None]:
    """Create a new short link and return its public representation.

    A new code is minted on every call by design: each link is an independent unit of analytics,
    so two campaigns pointing at the same URL keep separate stats. Safe-retry deduplication is a
    separate concern handled by the Idempotency-Key layer, not here.

    NEXT: bulk creation (`POST /shorten/bulk`). Descoped for the time-box because partial-success
    and batch-level idempotency semantics add surface disproportionate to their value here.
    NEXT: opt-in destination dedup (`dedup: true`) reusing an active link with the same
    normalized URL. Kept off by default and unbuilt because a URL-keyed cache does not survive
    multi-tenancy — the key must become `(owner, url_hash)` once auth exists, or user B would
    receive user A's link and analytics. Normalization would feed the hash only; the stored and
    redirected URL must stay verbatim.

    Args:
        repo: Storage abstraction.
        settings: Process configuration (for building the short URL).
        metrics: Counters to bump on success.
        url: Destination, stored verbatim.
        label: Optional label metadata.
        expires_at: Optional expiry.

    Returns:
        A tuple of (code, short_url, expires_at).

    Raises:
        InvalidRequestError: on a bad URL scheme or an expiry already in the past.
    """
    expires_naive = _validate_and_prepare_expiry(url, expires_at)

    created_at = _utcnow_naive()
    for _ in range(_MAX_CODE_ATTEMPTS):
        code = generate_code()
        try:
            link = repo.create_link(
                code=code,
                original_url=url,
                label=label,
                created_at=created_at,
                expires_at=expires_naive,
            )
        except DuplicateCodeError:
            # The DB's UNIQUE(code) constraint arbitrated a collision; try a fresh code. Racing
            # this in the database rather than the app keeps the logic correct under concurrency.
            continue
        metrics.incr_links_created()
        short_url = f"{settings.base_url}/{link.code}"
        return link.code, short_url, expires_at

    # Exhausting the budget means the keyspace is pathologically full; fail loudly.
    raise RuntimeError("Could not generate a unique code after several attempts.")


def create_short_links_bulk(
    repo: Repository,
    settings: Settings,
    metrics: Metrics,
    *,
    items: list[ShortenRequest],
) -> list[tuple[str, str, datetime | None]]:
    """Create many links atomically, validating the whole batch before any write.

    The contract is transactional and all-or-nothing: every item is validated up front, and if
    any fails the batch is rejected with the full list of failures and nothing is created. This
    is what keeps the batch-level Idempotency-Key sound — an atomic batch that a crash rolls back
    to zero rows can be retried under the same key without doubling the survivors. A partial-success
    (207) variant is intentionally not built: it would break atomicity and force per-item keys.

    Each item still gets its own new code — bulk does not deduplicate destinations.

    Args:
        repo: Storage abstraction.
        settings: Process configuration (for building short URLs).
        metrics: Counters; bumped by the batch size on success.
        items: The parsed batch. Size bounds are enforced by the caller.

    Returns:
        A list of (code, short_url, expires_at) tuples, aligned with ``items`` order.

    Raises:
        BulkValidationError: if any item has a bad URL or past expiry — nothing is created.
    """
    failures: list[BulkItemFailure] = []
    prepared: list[tuple[str, str | None, datetime | None]] = []
    for index, item in enumerate(items):
        try:
            expires_naive = _validate_and_prepare_expiry(item.url, item.expires_at)
        except InvalidRequestError as exc:
            # Collect rather than raise on first failure: a bulk client wants every bad row at
            # once so it can fix them in a single pass, not one round-trip per typo.
            failures.append(BulkItemFailure(index=index, error=str(exc)))
            continue
        prepared.append((item.url, item.label, expires_naive))

    if failures:
        raise BulkValidationError(failures)

    created_at = _utcnow_naive()
    for _ in range(_MAX_CODE_ATTEMPTS):
        codes = _distinct_codes(len(prepared))
        rows = [
            NewLink(
                code=code,
                original_url=url,
                label=label,
                created_at=created_at,
                expires_at=expires_naive,
            )
            for code, (url, label, expires_naive) in zip(codes, prepared)
        ]
        try:
            links = repo.create_links_bulk(rows)
        except DuplicateCodeError:
            # A single clash fails the atomic commit; regenerate every code and redo the whole
            # batch. Cheap because clashes against a 62**7 space are astronomically rare.
            # NEXT: for a high-volume, adversarially-stressed batch path, swap this whole-batch
            # retry for a per-row SAVEPOINT (begin_nested) so one clash rolls back only its row
            # rather than amplifying into O(N) redundant work — better blast-radius containment.
            # NEXT: a 207 partial-success variant (per-item results) for throughput; it would
            # abandon atomicity and therefore require per-item Idempotency-Keys.
            continue
        metrics.incr_links_created(len(links))
        return [
            (link.code, f"{settings.base_url}/{link.code}", item.expires_at)
            for link, item in zip(links, items)
        ]

    raise RuntimeError("Could not generate unique codes for the batch after several attempts.")


def resolve(repo: Repository, *, code: str, incoming_query: str) -> ResolvedLink:
    """Resolve a code to a redirect target, honouring expiry and deactivation.

    Args:
        repo: Storage abstraction.
        code: The short code from the path.
        incoming_query: Raw query string on the inbound request, merged into the destination.

    Returns:
        A :class:`ResolvedLink` with the link id and the final Location.

    Raises:
        LinkNotFoundError: if no link has this code.
        LinkGoneError: if the link is deactivated or past its expiry.
    """
    link = repo.get_link_by_code(code)
    if link is None:
        raise LinkNotFoundError(code)

    # 410 (Gone), not 404: the resource existed and was intentionally retired or expired.
    # Distinguishing the two lets a client tell "never existed" from "no longer valid".
    if not link.is_active:
        raise LinkGoneError(code)
    if link.expires_at is not None and link.expires_at <= _utcnow_naive():
        raise LinkGoneError(code)

    location = merge_utm(link.original_url, incoming_query)
    return ResolvedLink(link_id=link.id, location=location)


def deactivate_link(repo: Repository, *, code: str) -> None:
    """Deactivate a link so it resolves to ``410`` instead of redirecting.

    A soft delete by design: the link and its click history survive, so its stats remain
    queryable and the code is never reissued to a different destination. The operation is
    naturally idempotent — deactivating an already-inactive link is a no-op with the same
    outcome — so it needs no Idempotency-Key machinery.

    Args:
        repo: Storage abstraction.
        code: The short code to retire.

    Raises:
        LinkNotFoundError: if no link has this code. A missing link is a ``404`` rather than a
            silent success, so a client cannot mistake "nothing to deactivate" for "done".
    """
    if repo.set_link_active(code, active=False) is None:
        raise LinkNotFoundError(code)


def build_stats(repo: Repository, *, code: str) -> StatsResponse:
    """Assemble the analytics payload for a code.

    Args:
        repo: Storage abstraction.
        code: The short code to report on.

    Returns:
        A fully-populated :class:`StatsResponse`.

    Raises:
        LinkNotFoundError: if no link has this code.
    """
    link = repo.get_link_by_code(code)
    if link is None:
        raise LinkNotFoundError(code)

    stats = repo.get_click_stats(link.id)
    return StatsResponse(
        code=link.code,
        original_url=link.original_url,
        label=link.label,
        created_at=link.created_at,
        expires_at=link.expires_at,
        is_active=link.is_active,
        total_clicks=stats.total_clicks,
        unique_visitors_approx=stats.unique_visitors_approx,
        clicks_by_day=[ClicksByDay(day=d, clicks=c) for d, c in stats.clicks_by_day],
        top_referrers=[TopReferrer(referrer=r, clicks=c) for r, c in stats.top_referrers],
    )


def record_click(
    settings: Settings,
    metrics: Metrics,
    session_factory: Callable[[], Session],
    *,
    link_id: int,
    client_host: str | None,
    referrer: str | None,
    user_agent: str | None,
) -> None:
    """Persist a click event on a best-effort basis.

    Runs off the redirect's critical path (via BackgroundTasks) so that a failing or slow
    analytics write can never degrade the redirect itself — the core contract this service must
    keep. Every failure, including the injected chaos faults, is swallowed and logged, never
    re-raised. It opens its own session because the request-scoped one is already closed by the
    time this runs after the response.

    Args:
        settings: Process configuration, including the chaos toggles and the IP hash salt.
        metrics: Counters; a dropped write bumps the error counter.
        session_factory: Callable returning a fresh DB session for this background write.
        link_id: FK of the link that was resolved.
        client_host: Raw client IP, hashed here and never stored raw.
        referrer: Inbound Referer header, if any.
        user_agent: Inbound User-Agent header, if any.
    """
    try:
        # --- Chaos hook: fault injection lives here, at the point the fault would occur. ---
        # Middleware wraps the request/response lifecycle and cannot touch a BackgroundTask,
        # which runs after the response is sent; injecting the fault anywhere else would prove
        # nothing about this path. Latency is applied first so a slow write is simulated even
        # when the write is also made to fail.
        if settings.chaos_analytics_latency_ms > 0:
            time.sleep(settings.chaos_analytics_latency_ms / 1000.0)
        if settings.chaos_analytics_error_rate > 0 and (
            random.random() < settings.chaos_analytics_error_rate
        ):
            raise RuntimeError("Injected analytics failure (chaos).")

        ip_hash = hash_ip(client_host, settings.ip_hash_salt) if client_host else None
        session = session_factory()
        try:
            repo = SQLiteRepository(session)
            repo.record_click(
                link_id=link_id,
                clicked_at=_utcnow_naive(),
                referrer=referrer,
                user_agent=user_agent,
                ip_hash=ip_hash,
            )
        finally:
            session.close()
    except Exception:
        # Best-effort by design: analytics is secondary to the redirect, which has already been
        # served. We count and log the loss for observability, but never propagate — propagating
        # would be meaningless (there is no response left to affect) and risks crashing the
        # worker thread.
        metrics.incr_errors()
        logger.warning("Dropped click for link_id=%s (best-effort)", link_id, exc_info=True)


def build_request_hash(payload: dict) -> str:
    """Hash a request body for Idempotency-Key conflict detection.

    Canonicalises via sorted-key JSON so that semantically identical bodies with different key
    ordering are treated as the same request, while any real difference is detected.

    Args:
        payload: The parsed request body.

    Returns:
        A hex sha256 digest of the canonical form.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
