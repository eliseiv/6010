"""Service site published from CRM (admin API v1.12, migration 0003_crm_site)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import CheckConstraint, Date, DateTime, SmallInteger, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class SiteSettings(Base):
    """The site frame: one row, ``id = 1``. No row = the site is not published."""

    __tablename__ = "crm_site"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    app_name: Mapped[str] = mapped_column(Text, nullable=False)
    support_email: Mapped[str] = mapped_column(Text, nullable=False)
    default_language: Mapped[str] = mapped_column(Text, nullable=False)
    # [{code, name, labels}] in the order of the language switcher.
    languages: Mapped[Any] = mapped_column(JSONB, nullable=False)
    revision: Mapped[str] = mapped_column(Text, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (CheckConstraint("id = 1", name="ck_crm_site_singleton"),)


class SitePage(Base):
    """One page in one language; ``content`` is Markdown or the home-page object."""

    __tablename__ = "crm_site_pages"

    page: Mapped[str] = mapped_column(Text, primary_key=True)
    lang: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    content: Mapped[Any] = mapped_column(JSONB, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "page IN ('home', 'privacy', 'terms', 'support')", name="ck_crm_site_pages_page"
        ),
    )
