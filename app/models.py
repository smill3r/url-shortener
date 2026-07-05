"""SQLAlchemy ORM models: the persistent shape of the domain.

Two tables only, matching the two things the product must remember: the links themselves and an
append-only log of clicks against them. The click table carries no raw IP by design — only a
salted, truncated hash — so that analytics can approximate unique visitors without retaining
personal data it does not need.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Link(Base):
    """A single short link and its metadata.

    Attributes:
        id: Surrogate primary key.
        code: The public short code; UNIQUE and indexed because every redirect looks up by it.
        original_url: The destination, stored verbatim and never normalized — normalization
            would risk dropping a fragment or reordering query params and thus silently
            changing where the visitor lands.
        label: Optional human label; metadata only, never part of the code.
        created_at: Creation timestamp (UTC).
        expires_at: Optional expiry; a link past this resolves to ``410`` rather than redirect.
        is_active: Soft-delete flag; deactivated links resolve to ``410``, preserving their
            history and analytics instead of hard-deleting them.
    """

    __tablename__ = "links"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True, nullable=False)
    original_url: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    clicks: Mapped[list["Click"]] = relationship(back_populates="link")


class Click(Base):
    """An append-only record of one redirect event.

    Rows are only ever inserted, never updated — a click is a historical fact. Every field
    except the foreign key is nullable because click recording is best-effort: a missing
    referrer or an un-derivable IP must never block the insert.

    Attributes:
        id: Surrogate primary key.
        link_id: FK to the resolved link; indexed because stats aggregate by it.
        clicked_at: When the redirect happened (UTC).
        referrer: Inbound ``Referer`` header, if any.
        user_agent: Inbound ``User-Agent`` header, if any.
        ip_hash: ``sha256(ip + salt)[:16]`` — pseudonymised, never the raw IP.
    """

    __tablename__ = "clicks"

    id: Mapped[int] = mapped_column(primary_key=True)
    link_id: Mapped[int] = mapped_column(
        ForeignKey("links.id"), index=True, nullable=False
    )
    clicked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    referrer: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    ip_hash: Mapped[str | None] = mapped_column(String(16), nullable=True)

    link: Mapped["Link"] = relationship(back_populates="clicks")


# Composite index for the stats query, which filters clicks by link and buckets them by day.
# Declared explicitly so the aggregation path is fast without scanning the whole click log.
Index("ix_clicks_link_id_clicked_at", Click.link_id, Click.clicked_at)
