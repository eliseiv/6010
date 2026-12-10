"""API-key authentication. Constant-time comparison (05-security.md, ADR-003)."""

from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException

from app.core.config import Settings, get_settings
from app.core.errors import UnauthorizedError

API_KEY_HEADER = "X-API-Key"
ADMIN_KEY_HEADER = "X-Admin-Key"


async def require_api_key(
    x_api_key: str | None = Header(default=None, alias=API_KEY_HEADER),
) -> None:
    """FastAPI dependency enforcing a valid X-API-Key.

    Uses secrets.compare_digest for constant-time comparison to avoid timing
    attacks. Applied to all /api/* routers; /health is excluded.
    """
    expected = get_settings().API_KEY
    if x_api_key is None or not secrets.compare_digest(x_api_key, expected):
        raise UnauthorizedError("Missing or invalid API key.")


async def require_admin_key(
    settings: Annotated[Settings, Depends(get_settings)],
    x_admin_key: str | None = Header(default=None, alias=ADMIN_KEY_HEADER),
) -> None:
    """FastAPI dependency enforcing X-Admin-Key on /v1/admin (CRM Admin API).

    Fail-closed: an empty ADMIN_API_SECRET rejects every request. The error body
    is the CRM contract's {"detail": ...}, not the public API error envelope.
    """
    expected = settings.ADMIN_API_SECRET
    if (
        not expected
        or x_admin_key is None
        or not secrets.compare_digest(x_admin_key.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(status_code=401, detail="Invalid admin key")
