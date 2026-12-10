"""Runtime configuration: environment tunables with CRM overrides from the database.

The chat flow reads the effective values once per request, so a CRM write is
honoured by every worker on the next request, without a redeploy. The list the
CRM sees and the values the code uses come from the same resolution function.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.models.runtime_setting import RuntimeSetting
from app.services import credentials
from app.services.provider_costs import OPENAI_SELECTABLE_MODELS

logger = get_logger(__name__)

# Context window shared by every selectable model; budget + answer must fit into it.
CONTEXT_WINDOW_TOKENS = 128_000


class SettingValueError(ValueError):
    """A value is outside the bounds this instance can safely apply."""


class UnknownSettingError(LookupError):
    """The setting id is not in this service's allowlist."""


class SettingConflictError(RuntimeError):
    """The setting was changed by another operator since it was read."""


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """One editable `Settings` field; secrets and infrastructure are never listed."""

    setting_id: str
    env_field: str
    kind: Literal["integer", "model"]
    label: str
    group: str
    description: str
    minimum: int = 0
    maximum: int = 0

    def base_value(self, settings: Settings) -> str | int:
        """Return the environment-backed value before a database override."""
        value: object = getattr(settings, self.env_field)
        if isinstance(value, bool) or not isinstance(value, str | int):
            raise TypeError(f"{self.env_field} must be a string or an integer")
        return value

    def parse(self, value: object, settings: Settings) -> str | int:
        """Validate a submitted or stored value and return its typed form."""
        if self.kind == "model":
            allowed = {*OPENAI_SELECTABLE_MODELS, self.base_value(settings)}
            if not isinstance(value, str) or value not in allowed:
                raise SettingValueError(f"{self.setting_id} must be one of the declared options")
            return value
        if isinstance(value, bool) or not isinstance(value, str | int):
            raise SettingValueError(f"{self.setting_id} must be an integer")
        text = str(value).strip()
        if not text.isascii() or not text.isdigit() or len(text) > len(str(self.maximum)):
            raise SettingValueError(f"{self.setting_id} must be an integer")
        number = int(text)
        if not self.minimum <= number <= self.maximum:
            raise SettingValueError(
                f"{self.setting_id} must be between {self.minimum} and {self.maximum}"
            )
        return number


OPENAI_MODEL = "openai_model"
MAX_OUTPUT_TOKENS = "max_output_tokens"
CONTEXT_TOKEN_BUDGET = "context_token_budget"
HISTORY_MESSAGE_LIMIT = "history_message_limit"

SETTING_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        OPENAI_MODEL,
        "OPENAI_MODEL",
        "model",
        "Модель ответов чата",
        "Модель",
        "Модель OpenAI, которой сервис отвечает на сообщения чата.",
    ),
    SettingSpec(
        MAX_OUTPUT_TOKENS,
        "MAX_OUTPUT_TOKENS",
        "integer",
        "Максимальная длина ответа, токенов",
        "Лимиты",
        "Верхняя граница одного ответа модели.",
        1,
        16_384,
    ),
    SettingSpec(
        CONTEXT_TOKEN_BUDGET,
        "CONTEXT_TOKEN_BUDGET",
        "integer",
        "Бюджет контекста, токенов",
        "Лимиты",
        "Сколько токенов транскрибации, саммари и истории уходит в один запрос к модели.",
        1_000,
        126_000,
    ),
    SettingSpec(
        HISTORY_MESSAGE_LIMIT,
        "HISTORY_MESSAGE_LIMIT",
        "integer",
        "Сообщений истории в контексте",
        "Лимиты",
        "Сколько последних сообщений треда передаётся модели.",
        1,
        200,
    ),
)
_SPEC_BY_ID: dict[str, SettingSpec] = {spec.setting_id: spec for spec in SETTING_SPECS}


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    """Effective per-request configuration of the chat flow."""

    openai_api_key: str
    model: str
    max_output_tokens: int
    token_budget: int
    history_limit: int


def _effective(spec: SettingSpec, row: RuntimeSetting | None, settings: Settings) -> str | int:
    if row is not None:
        try:
            return spec.parse(row.value, settings)
        except SettingValueError:
            logger.warning("Stored setting %s is invalid; using the environment", spec.setting_id)
    return spec.base_value(settings)


async def _rows(session: AsyncSession) -> dict[str, RuntimeSetting]:
    return {row.setting_id: row for row in await session.scalars(select(RuntimeSetting))}


async def load_runtime_config(session: AsyncSession, settings: Settings) -> RuntimeConfig:
    """Resolve the effective settings and the OpenAI key for one request."""
    rows = await _rows(session)
    values = {
        spec.setting_id: _effective(spec, rows.get(spec.setting_id), settings)
        for spec in SETTING_SPECS
    }
    try:
        api_key = await credentials.resolve(session, settings, credentials.OPENAI_API_KEY)
    except credentials.CredentialUnavailableError:
        # Falling back to .env would silently ignore a CRM write: fail the LLM call instead.
        logger.error("Stored openai.api_key cannot be decrypted; LLM calls are disabled")
        api_key = ""
    return RuntimeConfig(
        openai_api_key=api_key,
        model=str(values[OPENAI_MODEL]),
        max_output_tokens=int(values[MAX_OUTPUT_TOKENS]),
        token_budget=int(values[CONTEXT_TOKEN_BUDGET]),
        history_limit=int(values[HISTORY_MESSAGE_LIMIT]),
    )


def _item(spec: SettingSpec, row: RuntimeSetting | None, settings: Settings) -> dict[str, Any]:
    value = str(_effective(spec, row, settings))
    item: dict[str, Any] = {
        "setting_id": spec.setting_id,
        "type": "enum" if spec.kind == "model" else "string",
        "label": spec.label,
        "value": value,
        "group": spec.group,
        "description": spec.description,
        "readonly": False,
        "updated_at": row.updated_at if row is not None else None,
    }
    if spec.kind == "model":
        models = dict.fromkeys((*OPENAI_SELECTABLE_MODELS, str(spec.base_value(settings))))
        item["options"] = [{"value": model, "label": model} for model in models]
    else:
        item["description"] = f"{spec.description} Допустимо: {spec.minimum}–{spec.maximum}."
        item["constraints"] = {"max_length": len(str(spec.maximum))}
    return item


async def list_settings(session: AsyncSession, settings: Settings) -> list[dict[str, Any]]:
    rows = await _rows(session)
    return [_item(spec, rows.get(spec.setting_id), settings) for spec in SETTING_SPECS]


def _same_version(current: datetime | None, expected: datetime) -> bool:
    if current is None:
        return False
    if expected.tzinfo is None:
        expected = expected.replace(tzinfo=UTC)
    return current == expected


def _check_context_window(
    spec: SettingSpec,
    next_value: str | int,
    rows: dict[str, RuntimeSetting],
    settings: Settings,
) -> None:
    """Reject a budget/answer pair that no selectable model can serve."""
    if spec.setting_id not in (MAX_OUTPUT_TOKENS, CONTEXT_TOKEN_BUDGET):
        return
    pair = {
        sid: int(_effective(_SPEC_BY_ID[sid], rows.get(sid), settings))
        for sid in (MAX_OUTPUT_TOKENS, CONTEXT_TOKEN_BUDGET)
    }
    pair[spec.setting_id] = int(next_value)
    if sum(pair.values()) > CONTEXT_WINDOW_TOKENS:
        raise SettingValueError(
            f"{CONTEXT_TOKEN_BUDGET} + {MAX_OUTPUT_TOKENS} must not exceed "
            f"{CONTEXT_WINDOW_TOKENS} (the model context window)"
        )


async def patch_setting(
    session: AsyncSession,
    settings: Settings,
    setting_id: str,
    value: object,
    *,
    if_updated_at: datetime | None,
    actor: str | None,
) -> dict[str, Any]:
    """Persist one validated override used by subsequent requests on all workers."""
    spec = _SPEC_BY_ID.get(setting_id)
    if spec is None:
        raise UnknownSettingError(setting_id)
    rows = {
        row.setting_id: row
        for row in await session.scalars(select(RuntimeSetting).with_for_update())
    }
    row = rows.get(setting_id)
    if if_updated_at is not None and not _same_version(
        row.updated_at if row is not None else None, if_updated_at
    ):
        raise SettingConflictError("setting was changed by another operator")
    next_value = spec.parse(value, settings)
    previous_value = _effective(spec, row, settings)
    if next_value == previous_value:
        return {
            **_item(spec, row, settings),
            "previous_value": str(previous_value),
            "changed": False,
            "effective_after_seconds": 0,
        }
    _check_context_window(spec, next_value, rows, settings)

    now = datetime.now(UTC)
    if row is None:
        row = RuntimeSetting(setting_id=setting_id, created_at=now)
        session.add(row)
    row.value = str(next_value)
    row.last_actor = (actor or "admin")[:255]
    row.updated_at = now
    try:
        await session.flush()
    except IntegrityError as exc:
        raise SettingConflictError("setting was changed by another operator") from exc
    logger.info(
        "Setting %s changed by %s: %s -> %s",
        setting_id,
        actor or "admin",
        previous_value,
        next_value,
    )
    return {
        **_item(spec, row, settings),
        "previous_value": str(previous_value),
        "changed": True,
        "effective_after_seconds": 0,
    }
