"""Paid-upstream accounting: the model price table, per-call cost and daily totals.

Every OpenAI call is persisted as one `provider_usage` row. NULL means "not
measured" and is never turned into zero, neither per row nor in a daily sum.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Date, case, cast, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.provider_usage import ProviderUsage

logger = get_logger(__name__)

OPENAI_PROVIDER = "openai"
CHAT_COMPLETIONS = "chat.completions"
MAX_COST_PERIOD_DAYS = 92

OUTCOME_OK = "ok"
# OpenAI answered with an HTTP error: no completion was generated, nothing is billed.
OUTCOME_REJECTED = "rejected"
# The request was sent but no response arrived (timeout, dropped connection).
OUTCOME_UNKNOWN = "unknown"

_MILLION = Decimal(1_000_000)
_COST_QUANTUM = Decimal("0.00000001")
_SNAPSHOT_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_STANDARD_SERVICE_TIERS = frozenset({"auto", "default"})


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """Standard-tier USD prices per one million text tokens."""

    input_usd: Decimal
    cached_input_usd: Decimal
    output_usd: Decimal


# The only place model prices live. Source: https://developers.openai.com/api/docs/pricing
# (Standard tier, text tokens), read 2026-12-11. A dated snapshot resolves to its alias
# unless it is listed in OPENAI_UNPRICED_SNAPSHOTS. A model missing here is unmeasured.
OPENAI_PRICES_PER_MILLION_TOKENS: dict[str, ModelPrice] = {
    "gpt-4.1": ModelPrice(Decimal("2.00"), Decimal("0.50"), Decimal("8.00")),
    "gpt-4.1-mini": ModelPrice(Decimal("0.40"), Decimal("0.10"), Decimal("1.60")),
    "gpt-4o": ModelPrice(Decimal("2.50"), Decimal("1.25"), Decimal("10.00")),
    "gpt-4o-mini": ModelPrice(Decimal("0.15"), Decimal("0.075"), Decimal("0.60")),
}
# Snapshot whose price differed from its alias and is not on the pricing page.
OPENAI_UNPRICED_SNAPSHOTS: frozenset[str] = frozenset({"gpt-4o-2024-05-13"})
# Models an operator may select: priced, and accepting the `max_tokens` parameter we send.
OPENAI_SELECTABLE_MODELS: tuple[str, ...] = tuple(OPENAI_PRICES_PER_MILLION_TOKENS)


@dataclass(frozen=True, slots=True)
class ProviderCall:
    """Usage of one upstream call; None means not measured."""

    provider: str
    operation: str
    outcome: str
    model: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: Decimal | None = None


class CostPeriodError(ValueError):
    """The requested daily-cost period violates the CRM contract."""


def openai_model_price(model: str) -> ModelPrice | None:
    """Return the price of a model alias or dated snapshot, if it is known."""
    if model in OPENAI_UNPRICED_SNAPSHOTS:
        return None
    exact = OPENAI_PRICES_PER_MILLION_TOKENS.get(model)
    if exact is not None:
        return exact
    return OPENAI_PRICES_PER_MILLION_TOKENS.get(_SNAPSHOT_SUFFIX.sub("", model))


def openai_cost_usd(
    model: str,
    *,
    input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
) -> Decimal | None:
    """Price one response from its reported usage; unknown models stay unmeasured."""
    price = openai_model_price(model)
    if price is None or min(input_tokens, cached_input_tokens, output_tokens) < 0:
        return None
    cached = min(cached_input_tokens, input_tokens)
    cost = (
        (input_tokens - cached) * price.input_usd
        + cached * price.cached_input_usd
        + output_tokens * price.output_usd
    ) / _MILLION
    return cost.quantize(_COST_QUANTUM)


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def openai_chat_call(response: object, requested_model: str) -> ProviderCall:
    """Build the usage record of one Chat Completions response.

    Only standard-tier usage is priced: other service tiers bill at other rates.
    """
    reported_model = getattr(response, "model", None)
    model = reported_model if isinstance(reported_model, str) and reported_model else None
    usage = getattr(response, "usage", None)
    input_tokens = _int_or_none(getattr(usage, "prompt_tokens", None))
    output_tokens = _int_or_none(getattr(usage, "completion_tokens", None))
    total_tokens = _int_or_none(getattr(usage, "total_tokens", None))
    details = getattr(usage, "prompt_tokens_details", None)
    cached_tokens = _int_or_none(getattr(details, "cached_tokens", None))
    service_tier = getattr(response, "service_tier", None)

    cost: Decimal | None = None
    if (
        input_tokens is not None
        and output_tokens is not None
        and (service_tier is None or service_tier in _STANDARD_SERVICE_TIERS)
    ):
        cost = openai_cost_usd(
            model or requested_model,
            input_tokens=input_tokens,
            cached_input_tokens=cached_tokens or 0,
            output_tokens=output_tokens,
        )
    return ProviderCall(
        provider=OPENAI_PROVIDER,
        operation=CHAT_COMPLETIONS,
        outcome=OUTCOME_OK,
        model=model or requested_model,
        input_tokens=input_tokens,
        cached_input_tokens=cached_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cost_usd=cost,
    )


def openai_rejected_call(requested_model: str) -> ProviderCall:
    """An HTTP error response: no tokens were processed, the call costs nothing."""
    return ProviderCall(
        provider=OPENAI_PROVIDER,
        operation=CHAT_COMPLETIONS,
        outcome=OUTCOME_REJECTED,
        model=requested_model,
        input_tokens=0,
        cached_input_tokens=0,
        output_tokens=0,
        total_tokens=0,
        cost_usd=Decimal(0),
    )


def openai_unknown_call(requested_model: str) -> ProviderCall:
    """A sent request with no response: OpenAI may have billed it, the amount is unknowable."""
    return ProviderCall(
        provider=OPENAI_PROVIDER,
        operation=CHAT_COMPLETIONS,
        outcome=OUTCOME_UNKNOWN,
        model=requested_model,
    )


class UsageRecorder:
    """Persists provider calls in their own transaction, independent of the request's.

    A failed chat turn rolls the request session back; the money was spent anyway,
    so the usage row must not share that transaction.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self.transcription_id: uuid.UUID | None = None

    async def record(self, call: ProviderCall) -> None:
        """Store one call. Never raises: accounting must not break the chat turn."""
        try:
            async with self._session_factory() as session:
                session.add(
                    ProviderUsage(
                        transcription_id=self.transcription_id,
                        provider=call.provider,
                        operation=call.operation,
                        model=call.model,
                        outcome=call.outcome,
                        input_tokens=call.input_tokens,
                        cached_input_tokens=call.cached_input_tokens,
                        output_tokens=call.output_tokens,
                        total_tokens=call.total_tokens,
                        cost_usd=call.cost_usd,
                    )
                )
                await session.commit()
        except Exception:
            logger.exception(
                "Provider usage not persisted: provider=%s model=%s outcome=%s "
                "input=%s cached=%s output=%s cost_usd=%s",
                call.provider,
                call.model,
                call.outcome,
                call.input_tokens,
                call.cached_input_tokens,
                call.output_tokens,
                call.cost_usd,
            )


def parse_cost_period(date_from: str | None, date_to: str | None) -> tuple[date, date]:
    """Validate an inclusive UTC `YYYY-MM-DD` period of at most 92 days."""
    if date_from is None or date_to is None:
        raise CostPeriodError("date_from and date_to are required")
    try:
        if len(date_from) != 10 or len(date_to) != 10:
            raise ValueError
        start, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
    except ValueError as exc:
        raise CostPeriodError("date_from and date_to must be YYYY-MM-DD") from exc
    if start > end:
        raise CostPeriodError("date_from must not be after date_to")
    if (end - start).days + 1 > MAX_COST_PERIOD_DAYS:
        raise CostPeriodError(f"period must not exceed {MAX_COST_PERIOD_DAYS} days")
    return start, end


async def daily_costs(
    session: AsyncSession,
    *,
    date_from: date,
    date_to: date,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    """One row per UTC day and provider; a partly measured sum stays NULL."""
    day = cast(func.timezone(literal_column("'UTC'"), ProviderUsage.created_at), Date).label("day")
    calls = func.count()
    grouped = (
        select(
            day,
            ProviderUsage.provider.label("provider"),
            case(
                (calls == func.count(ProviderUsage.cost_usd), func.sum(ProviderUsage.cost_usd))
            ).label("spend_usd"),
            calls.label("requests"),
            case(
                (
                    calls == func.count(ProviderUsage.total_tokens),
                    func.sum(ProviderUsage.total_tokens),
                )
            ).label("tokens"),
        )
        .where(
            ProviderUsage.created_at >= datetime.combine(date_from, time.min, tzinfo=UTC),
            ProviderUsage.created_at
            < datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=UTC),
        )
        .group_by("day", "provider")
    )
    total = int(await session.scalar(select(func.count()).select_from(grouped.subquery())) or 0)
    rows = (
        await session.execute(grouped.order_by("day", "provider").limit(limit).offset(offset))
    ).all()
    return {
        "total": total,
        "items": [
            {
                "date": row.day.isoformat(),
                "provider": row.provider,
                "spend_usd": None if row.spend_usd is None else float(row.spend_usd),
                "requests": int(row.requests),
                "tokens": None if row.tokens is None else float(row.tokens),
            }
            for row in rows
        ],
    }
