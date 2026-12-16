"""crm site: service site published from CRM (admin API v1.12)

Revision ID: 0003_crm_site
Revises: 0002_crm_admin
Create Date: 2026-12-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003_crm_site"
down_revision: str | None = "0002_crm_admin"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "crm_site",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("app_name", sa.Text(), nullable=False),
        sa.Column("support_email", sa.Text(), nullable=False),
        sa.Column("default_language", sa.Text(), nullable=False),
        sa.Column("languages", postgresql.JSONB(), nullable=False),
        sa.Column("revision", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("id = 1", name="ck_crm_site_singleton"),
    )
    op.create_table(
        "crm_site_pages",
        sa.Column("page", sa.Text(), primary_key=True),
        sa.Column("lang", sa.Text(), primary_key=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "page IN ('home', 'privacy', 'terms', 'support')", name="ck_crm_site_pages_page"
        ),
    )


def downgrade() -> None:
    # Lossy: the published site is dropped; the public pages answer 404 again.
    op.drop_table("crm_site_pages")
    op.drop_table("crm_site")
