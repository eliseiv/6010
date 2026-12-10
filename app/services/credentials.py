"""CRM-managed credentials: write-only secrets layered over the `.env` values.

A value is stored Fernet-encrypted in `crm_credentials` and never leaves the
process: the API and the logs carry metadata and a fingerprint only.
Resolution order: CRM overlay ("" = explicitly disabled) -> environment.
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.models.crm_credential import CrmCredential

logger = get_logger(__name__)

OPENAI_API_KEY = "openai.api_key"
MAX_LENGTH = 4096
FINGERPRINT_LENGTH = 12


class CredentialUnavailableError(RuntimeError):
    """A stored value cannot be encrypted or decrypted (key missing or rotated away)."""


class CredentialValueError(ValueError):
    """A submitted value is rejected; the message never quotes the value."""


class UnknownCredentialError(LookupError):
    """The credential id is not one this service uses."""


@dataclass(frozen=True, slots=True)
class CredentialSpec:
    credential_id: str
    env_field: str
    label: str
    group: str
    description: str


CREDENTIAL_SPECS: tuple[CredentialSpec, ...] = (
    CredentialSpec(
        credential_id=OPENAI_API_KEY,
        env_field="OPENAI_API_KEY",
        label="Ключ OpenAI",
        group="OpenAI",
        description="Ключ, которым сервис вызывает Chat Completions для ответов чата.",
    ),
)
_SPEC_BY_ID = {spec.credential_id: spec for spec in CREDENTIAL_SPECS}


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]


@lru_cache(maxsize=4)
def _fernet(raw: str) -> MultiFernet | None:
    keys = [key.strip() for key in raw.split(",") if key.strip()]
    try:
        return MultiFernet([Fernet(key.encode("ascii")) for key in keys]) if keys else None
    except ValueError:
        return None


def encryption_configured(settings: Settings) -> bool:
    return _fernet(settings.CREDENTIALS_ENCRYPTION_KEY) is not None


def _encrypt(settings: Settings, value: str) -> str:
    fernet = _fernet(settings.CREDENTIALS_ENCRYPTION_KEY)
    if fernet is None:
        raise CredentialUnavailableError("CREDENTIALS_ENCRYPTION_KEY is not configured")
    return fernet.encrypt(value.encode("utf-8")).decode("ascii")


def _decrypt(settings: Settings, token: str) -> str:
    fernet = _fernet(settings.CREDENTIALS_ENCRYPTION_KEY)
    if fernet is None:
        raise CredentialUnavailableError("CREDENTIALS_ENCRYPTION_KEY is not configured")
    try:
        return fernet.decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as exc:
        raise CredentialUnavailableError("stored credential cannot be decrypted") from exc


def _env(settings: Settings, spec: CredentialSpec) -> str:
    value = getattr(settings, spec.env_field, "")
    return value if isinstance(value, str) else ""


async def resolve(session: AsyncSession, settings: Settings, credential_id: str) -> str:
    """Effective value: the overlay when one exists, else the environment.

    Raises CredentialUnavailableError when an overlay exists but cannot be read:
    silently answering from `.env` would ignore a CRM write.
    """
    spec = _SPEC_BY_ID[credential_id]
    stored = await session.scalar(
        select(CrmCredential.value_enc).where(CrmCredential.credential_id == credential_id)
    )
    return _decrypt(settings, stored) if stored is not None else _env(settings, spec)


def _item(settings: Settings, spec: CredentialSpec, row: CrmCredential | None) -> dict[str, Any]:
    if row is not None:
        source, stamp, updated_at = "overlay", row.fingerprint or None, row.updated_at
    else:
        value = _env(settings, spec)
        source, stamp, updated_at = ("env" if value else "unset"), None, None
        if value:
            stamp = fingerprint(value)
    return {
        "credential_id": spec.credential_id,
        "label": spec.label,
        "group": spec.group,
        "description": spec.description,
        "constraints": {"max_length": MAX_LENGTH},
        "configured": stamp is not None,
        "source": source,
        "fingerprint": stamp,
        "updated_at": updated_at,
    }


async def describe(session: AsyncSession, settings: Settings) -> list[dict[str, Any]]:
    """Metadata only. Stored values are not even decrypted here."""
    rows = {row.credential_id: row for row in await session.scalars(select(CrmCredential))}
    return [_item(settings, spec, rows.get(spec.credential_id)) for spec in CREDENTIAL_SPECS]


def _validate(value: str) -> None:
    if len(value) > MAX_LENGTH:
        raise CredentialValueError(f"Value is longer than {MAX_LENGTH} characters")
    if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in value):
        raise CredentialValueError("Value contains whitespace or control characters")


async def update(
    session: AsyncSession,
    settings: Settings,
    credential_id: str,
    value: str | None,
    *,
    actor: str | None,
) -> dict[str, Any]:
    """String -> encrypted overlay ("" disables); None -> back to `.env`."""
    spec = _SPEC_BY_ID.get(credential_id)
    if spec is None:
        raise UnknownCredentialError(credential_id)
    if value is not None:
        _validate(value)
        if not encryption_configured(settings):
            raise CredentialUnavailableError("CREDENTIALS_ENCRYPTION_KEY is not configured")
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext("crm-credentials"))))
    row = await session.get(CrmCredential, credential_id)
    before = _item(settings, spec, row)

    if value is None:
        changed = row is not None
        if row is not None:
            await session.delete(row)
            row = None
    else:
        stamp = fingerprint(value) if value else ""
        changed = row is None or row.fingerprint != stamp
        if changed:
            encrypted = _encrypt(settings, value)
            if row is None:
                row = CrmCredential(credential_id=credential_id)
                session.add(row)
            row.value_enc = encrypted
            row.fingerprint = stamp
            row.last_actor = (actor or "admin")[:255]
            row.updated_at = datetime.now(UTC)
    await session.flush()
    after = _item(settings, spec, row)
    if changed:
        # The log keeps where the value came from and its fingerprint, never the value.
        logger.info(
            "Credential %s changed by %s: %s/%s -> %s/%s",
            credential_id,
            actor or "admin",
            before["source"],
            before["fingerprint"],
            after["source"],
            after["fingerprint"],
        )
    return {**after, "changed": changed, "effective_after_seconds": 0}
