"""Pydantic request/response models and their OpenAPI examples.

These schemas are both the wire contract and the source of the auto-generated Swagger docs, so
the examples here are what pre-fill the "try it out" panel. Note that the target URL is typed as
a plain ``str``, not Pydantic's ``HttpUrl``: ``HttpUrl`` canonicalises (e.g. appends a trailing
slash), which would violate the promise to store and redirect the URL verbatim. Scheme
validation therefore happens explicitly in the service layer, where a bad URL becomes a ``400``
rather than Pydantic's automatic ``422``.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class ShortenRequest(BaseModel):
    """Body of ``POST /shorten``."""

    url: str = Field(
        ...,
        description="Destination URL. Must be http/https. Stored and redirected verbatim.",
        examples=["https://example.com/page?a=1"],
    )
    label: str | None = Field(
        default=None,
        description="Optional human-friendly label. Metadata only — never used as the code.",
        examples=["homepage-campaign"],
    )
    expires_at: datetime | None = Field(
        default=None,
        description="Optional ISO 8601 UTC expiry. After it, the link resolves to 410.",
        examples=["2026-12-31T23:59:59Z"],
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "url": "https://example.com/page?a=1",
                    "label": "homepage-campaign",
                    "expires_at": "2026-12-31T23:59:59Z",
                }
            ]
        }
    }


class ShortenResponse(BaseModel):
    """Body of a successful ``POST /shorten`` (``201``)."""

    code: str = Field(description="The generated short code.", examples=["aZ3kP9q"])
    short_url: str = Field(
        description="Fully-qualified short URL built from BASE_URL.",
        examples=["http://localhost:8000/aZ3kP9q"],
    )
    expires_at: datetime | None = Field(
        default=None,
        description="Echo of the expiry, if one was set.",
        examples=["2026-12-31T23:59:59Z"],
    )


class BulkShortenRequest(BaseModel):
    """Body of ``POST /shorten/bulk``.

    A minimum of one item is enforced here; the maximum is a runtime setting (``MAX_BULK``)
    checked in the route, since the cap is an operational bound the deployment tunes.
    """

    items: list[ShortenRequest] = Field(
        ...,
        min_length=1,
        description="Links to create. All-or-nothing: if any item is invalid the whole batch "
        "is rejected and nothing is created.",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "items": [
                        {"url": "https://example.com/a", "label": "a"},
                        {"url": "https://example.com/b", "expires_at": "2026-12-31T23:59:59Z"},
                    ]
                }
            ]
        }
    }


class BulkShortenResponse(BaseModel):
    """Body of a successful ``POST /shorten/bulk`` (``201``).

    Only a ``created`` list, no per-item error slots: because validation is all-or-nothing and
    runs before any write, a ``201`` means every item succeeded.
    """

    created: list[ShortenResponse] = Field(default_factory=list)


class BulkItemError(BaseModel):
    """One item's validation failure, positioned by its index in the request."""

    index: int = Field(description="Zero-based position of the failing item.", examples=[2])
    error: str = Field(examples=["URL must be a valid http or https URL."])


class BulkValidationErrorResponse(BaseModel):
    """Body of a rejected ``POST /shorten/bulk`` (``400``): which items were invalid, and why."""

    detail: str = Field(examples=["2 item(s) failed validation; nothing was created."])
    errors: list[BulkItemError] = Field(default_factory=list)


class ClicksByDay(BaseModel):
    """One day-bucket in the click timeline."""

    day: str = Field(description="Calendar day (YYYY-MM-DD, UTC).", examples=["2026-07-04"])
    clicks: int = Field(description="Clicks recorded that day.", examples=[42])


class TopReferrer(BaseModel):
    """One referrer and its click total."""

    referrer: str = Field(description="Referrer host or URL.", examples=["t.co"])
    clicks: int = Field(description="Clicks attributed to this referrer.", examples=[30])


class StatsResponse(BaseModel):
    """Body of ``GET /stats/{code}`` (``200``)."""

    code: str = Field(examples=["aZ3kP9q"])
    original_url: str = Field(examples=["https://example.com/page?a=1"])
    label: str | None = Field(default=None, examples=["homepage-campaign"])
    created_at: datetime = Field(examples=["2026-07-04T10:00:00Z"])
    expires_at: datetime | None = Field(default=None, examples=[None])
    is_active: bool = Field(examples=[True])
    total_clicks: int = Field(examples=[42])
    # "Approx" is honest labelling: uniqueness is estimated from a truncated IP hash, so
    # collisions are possible by construction. The truncation is a privacy choice, and the
    # metric is named to match what it can actually promise.
    unique_visitors_approx: int = Field(examples=[27])
    clicks_by_day: list[ClicksByDay] = Field(default_factory=list)
    top_referrers: list[TopReferrer] = Field(default_factory=list)


class HealthResponse(BaseModel):
    """Body of ``GET /health``."""

    status: str = Field(examples=["ok"])


class ReadyResponse(BaseModel):
    """Body of ``GET /ready``."""

    status: str = Field(examples=["ready"])
    database: str = Field(examples=["ok"])


class MetricsResponse(BaseModel):
    """Body of ``GET /metrics``.

    Deliberately flat counters, no latency percentiles: an in-process histogram is real code for
    zero requirement here, and percentiles are a metrics backend's job (Prometheus) in
    production.
    """

    redirects: int = Field(examples=[128])
    errors: int = Field(examples=[3])
    links_created: int = Field(examples=[17])


class ErrorResponse(BaseModel):
    """Uniform error envelope used for documented non-2xx responses."""

    detail: str = Field(examples=["Unknown code"])
