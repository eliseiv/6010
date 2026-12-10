"""crm admin: provider_usage, runtime_settings, crm_credentials

Revision ID: 0002_crm_admin
Revises: 0001_initial_schema
Create Date: 2026-12-11

Assistant messages that predate cost accounting are backfilled as usage rows
with NULL tokens and cost: those calls were made but never measured, so their
days must read "not measured" rather than a measured zero.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002_crm_admin"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "provider_usage",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("transcription_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("cached_input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(18, 8), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["transcription_id"],
            ["transcriptions.id"],
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "outcome IN ('ok','rejected','unknown')",
            name="ck_provider_usage_outcome",
        ),
    )
    op.create_index("ix_provider_usage_created_at", "provider_usage", ["created_at"])
    op.create_index("ix_provider_usage_transcription_id", "provider_usage", ["transcription_id"])
    op.execute(
        "INSERT INTO provider_usage (transcription_id, provider, operation, outcome, created_at) "
        "SELECT transcription_id, 'openai', 'chat.completions', 'ok', created_at "
        "FROM chat_messages WHERE role = 'assistant'"
    )

    op.create_table(
        "runtime_settings",
        sa.Column("setting_id", sa.Text(), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("last_actor", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_table(
        "crm_credentials",
        sa.Column("credential_id", sa.Text(), primary_key=True),
        sa.Column("value_enc", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("last_actor", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("crm_credentials")
    op.drop_table("runtime_settings")
    op.drop_index("ix_provider_usage_transcription_id", table_name="provider_usage")
    op.drop_index("ix_provider_usage_created_at", table_name="provider_usage")
    op.drop_table("provider_usage")
