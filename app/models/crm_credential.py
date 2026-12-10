"""CrmCredential ORM model: CRM-written secret stored encrypted over the .env value."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CrmCredential(Base):
    """One credential overlay. No row = the environment value applies."""

    __tablename__ = "crm_credentials"

    credential_id: Mapped[str] = mapped_column(Text, primary_key=True)
    value_enc: Mapped[str] = mapped_column(Text, nullable=False)
    # Empty for a "disabled" overlay (empty value).
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    last_actor: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
