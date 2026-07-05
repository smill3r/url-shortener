"""Storage abstraction: a ``Repository`` interface and its SQLite implementation.

Business logic depends on the interface, never on SQLAlchemy directly, so moving to Postgres or
Redis is a matter of adding an implementation rather than rewriting the service layer. The
scalability story therefore lives in this abstraction, not in the choice of engine — SQLite is
chosen to make evaluation friction-free, not because the design is bound to it.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Click, Link


class DuplicateCodeError(Exception):
    """Raised when inserting a link whose code already exists.

    Surfaced as a distinct type so the service can catch exactly this condition and retry with a
    fresh code, without swallowing unrelated integrity errors.
    """


@dataclass(frozen=True)
class ClickStats:
    """Aggregated click analytics for a single link.

    Attributes:
        total_clicks: Total click rows for the link.
        unique_visitors_approx: Distinct ``ip_hash`` count — approximate by construction, since
            the hash is truncated for privacy.
        clicks_by_day: Ordered (day, count) pairs.
        top_referrers: Ordered (referrer, count) pairs, highest first.
    """

    total_clicks: int
    unique_visitors_approx: int
    clicks_by_day: list[tuple[str, int]] = field(default_factory=list)
    top_referrers: list[tuple[str, int]] = field(default_factory=list)


@dataclass(frozen=True)
class NewLink:
    """A link to insert, before it has an id.

    The clean boundary for bulk insertion: the service builds these value objects and the
    repository turns them into rows, so the service never touches the ORM directly.

    Attributes:
        code: The generated short code.
        original_url: Destination, stored verbatim.
        label: Optional label metadata.
        created_at: Creation timestamp (naive UTC).
        expires_at: Optional expiry (naive UTC).
    """

    code: str
    original_url: str
    label: str | None
    created_at: datetime
    expires_at: datetime | None


class Repository(ABC):
    """Persistence contract the service layer programs against."""

    @abstractmethod
    def create_link(
        self,
        *,
        code: str,
        original_url: str,
        label: str | None,
        created_at: datetime,
        expires_at: datetime | None,
    ) -> Link:
        """Insert a new link.

        Raises:
            DuplicateCodeError: if ``code`` collides with an existing row.
        """

    @abstractmethod
    def get_link_by_code(self, code: str) -> Link | None:
        """Return the link with this code, or ``None`` if there is none."""

    @abstractmethod
    def create_links_bulk(self, rows: list[NewLink]) -> list[Link]:
        """Insert many links atomically.

        Either every row is committed or none is.

        Raises:
            DuplicateCodeError: if any code in the batch collides; the whole batch is rolled
                back so the caller can retry it with fresh codes.
        """

    @abstractmethod
    def set_link_active(self, code: str, *, active: bool) -> Link | None:
        """Set a link's active flag, returning the updated link or ``None`` if unknown."""

    @abstractmethod
    def record_click(
        self,
        *,
        link_id: int,
        clicked_at: datetime,
        referrer: str | None,
        user_agent: str | None,
        ip_hash: str | None,
    ) -> None:
        """Append one click row for a link."""

    @abstractmethod
    def get_click_stats(self, link_id: int, *, top_referrers_limit: int = 10) -> ClickStats:
        """Aggregate click analytics for a link."""

    @abstractmethod
    def ping(self) -> bool:
        """Return ``True`` if the store answers a trivial query (readiness probe)."""


class SQLiteRepository(Repository):
    """SQLAlchemy-backed :class:`Repository`.

    Named for the default engine but engine-agnostic in fact — it speaks the SQLAlchemy Core/ORM
    dialect and would work unchanged against Postgres. Each instance is request-scoped and wraps
    one :class:`Session`; it does not own the session's lifecycle beyond the operations it runs.
    """

    def __init__(self, session: Session) -> None:
        """Bind the repository to a request-scoped session.

        Args:
            session: The SQLAlchemy session this repository reads and writes through.
        """
        self._session = session

    def create_link(
        self,
        *,
        code: str,
        original_url: str,
        label: str | None,
        created_at: datetime,
        expires_at: datetime | None,
    ) -> Link:
        link = Link(
            code=code,
            original_url=original_url,
            label=label,
            created_at=created_at,
            expires_at=expires_at,
            is_active=True,
        )
        self._session.add(link)
        try:
            self._session.commit()
        except IntegrityError as exc:
            # The UNIQUE(code) constraint is the arbiter of the collision race: two concurrent
            # inserts with the same code cannot both win. Roll back and translate to a domain
            # error the service can retry, rather than leaking a driver exception upward.
            self._session.rollback()
            raise DuplicateCodeError(code) from exc
        self._session.refresh(link)
        return link

    def create_links_bulk(self, rows: list[NewLink]) -> list[Link]:
        links = [
            Link(
                code=row.code,
                original_url=row.original_url,
                label=row.label,
                created_at=row.created_at,
                expires_at=row.expires_at,
                is_active=True,
            )
            for row in rows
        ]
        self._session.add_all(links)
        try:
            # One commit for the whole batch: this is what makes the insert atomic. A collision
            # on any single row fails the commit, and the rollback below leaves zero rows — so a
            # keyed retry redoes the whole batch cleanly rather than doubling the survivors.
            self._session.commit()
        except IntegrityError as exc:
            self._session.rollback()
            raise DuplicateCodeError("bulk") from exc
        # No per-row refresh: expire_on_commit is off, so the autoincrement ids and the codes we
        # set are already populated on the instances — refreshing each would be N pointless
        # round-trips.
        return links

    def get_link_by_code(self, code: str) -> Link | None:
        return self._session.scalar(select(Link).where(Link.code == code))

    def set_link_active(self, code: str, *, active: bool) -> Link | None:
        # Soft state change, not a delete: flipping the flag preserves the row and its click
        # history, so a deactivated link's analytics remain queryable and the code is never
        # recycled to a different destination.
        link = self._session.scalar(select(Link).where(Link.code == code))
        if link is None:
            return None
        link.is_active = active
        self._session.commit()
        self._session.refresh(link)
        return link

    def record_click(
        self,
        *,
        link_id: int,
        clicked_at: datetime,
        referrer: str | None,
        user_agent: str | None,
        ip_hash: str | None,
    ) -> None:
        click = Click(
            link_id=link_id,
            clicked_at=clicked_at,
            referrer=referrer,
            user_agent=user_agent,
            ip_hash=ip_hash,
        )
        self._session.add(click)
        self._session.commit()

    def get_click_stats(self, link_id: int, *, top_referrers_limit: int = 10) -> ClickStats:
        total = (
            self._session.scalar(
                select(func.count(Click.id)).where(Click.link_id == link_id)
            )
            or 0
        )
        # COUNT(DISTINCT ip_hash) approximates uniques. NULL hashes (recording that could not
        # derive an IP) are excluded by COUNT DISTINCT semantics, which is the behaviour we want.
        unique_approx = (
            self._session.scalar(
                select(func.count(func.distinct(Click.ip_hash))).where(
                    Click.link_id == link_id
                )
            )
            or 0
        )

        # Bucket by calendar day. func.date() is portable across SQLite and Postgres for this
        # purpose; a timezone-aware deployment would normalise to UTC before bucketing.
        day_col = func.date(Click.clicked_at)
        by_day_rows = self._session.execute(
            select(day_col, func.count(Click.id))
            .where(Click.link_id == link_id)
            .group_by(day_col)
            .order_by(day_col)
        ).all()

        ref_rows = self._session.execute(
            select(Click.referrer, func.count(Click.id))
            .where(Click.link_id == link_id, Click.referrer.is_not(None))
            .group_by(Click.referrer)
            .order_by(func.count(Click.id).desc())
            .limit(top_referrers_limit)
        ).all()

        return ClickStats(
            total_clicks=int(total),
            unique_visitors_approx=int(unique_approx),
            clicks_by_day=[(str(day), int(count)) for day, count in by_day_rows],
            top_referrers=[(ref, int(count)) for ref, count in ref_rows],
        )

    def ping(self) -> bool:
        """Confirm the database answers, for the readiness probe.

        Returns:
            ``True`` on a successful trivial query; ``False`` if the query raises, which the
            readiness endpoint turns into a ``503``.
        """
        try:
            self._session.execute(select(1))
            return True
        except Exception:
            # Any failure here means "not ready to serve" — we care that the DB answered, not
            # why it didn't; the detail is logged at the call site.
            return False
