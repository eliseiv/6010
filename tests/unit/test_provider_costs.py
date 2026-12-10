"""Unit tests for the price table and per-call cost (no DB, no network)."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.provider_costs import (
    OPENAI_PRICES_PER_MILLION_TOKENS,
    OPENAI_SELECTABLE_MODELS,
    CostPeriodError,
    openai_chat_call,
    openai_cost_usd,
    openai_model_price,
    parse_cost_period,
)


def _response(model: str, prompt: int, cached: int | None, completion: int, tier: str | None):
    details = None if cached is None else SimpleNamespace(cached_tokens=cached)
    return SimpleNamespace(
        model=model,
        service_tier=tier,
        usage=SimpleNamespace(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            prompt_tokens_details=details,
        ),
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gpt-4o-mini", "0.75000000"),  # 0.15 + 0.60
        ("gpt-4o", "12.50000000"),  # 2.50 + 10.00
        ("gpt-4.1", "10.00000000"),  # 2.00 + 8.00
        ("gpt-4.1-mini", "2.00000000"),  # 0.40 + 1.60
    ],
)
def test_one_million_tokens_each_way(model: str, expected: str) -> None:
    cost = openai_cost_usd(
        model, input_tokens=1_000_000, cached_input_tokens=0, output_tokens=1_000_000
    )
    assert cost == Decimal(expected)


def test_cached_input_is_priced_at_the_cached_rate() -> None:
    cost = openai_cost_usd(
        "gpt-4o", input_tokens=1_000_000, cached_input_tokens=1_000_000, output_tokens=0
    )
    assert cost == Decimal("1.25000000")


def test_snapshot_resolves_to_alias_except_the_repriced_one() -> None:
    assert openai_model_price("gpt-4o-mini-2024-07-18") == openai_model_price("gpt-4o-mini")
    assert openai_model_price("gpt-4o-2024-08-06") == openai_model_price("gpt-4o")
    assert openai_model_price("gpt-4o-2024-05-13") is None
    assert openai_model_price("gpt-5") is None


def test_every_selectable_model_is_priced() -> None:
    assert set(OPENAI_SELECTABLE_MODELS) == set(OPENAI_PRICES_PER_MILLION_TOKENS)


def test_call_without_usage_is_unmeasured() -> None:
    call = openai_chat_call(SimpleNamespace(choices=[]), "gpt-4o-mini")
    assert (call.model, call.cost_usd, call.total_tokens) == ("gpt-4o-mini", None, None)


@pytest.mark.parametrize(("tier", "priced"), [(None, True), ("default", True), ("flex", False)])
def test_only_standard_tier_is_priced(tier: str | None, priced: bool) -> None:
    call = openai_chat_call(_response("gpt-4o-mini", 100, None, 10, tier), "gpt-4o-mini")
    assert (call.cost_usd is not None) is priced
    assert call.cached_input_tokens is None and call.total_tokens == 110


@pytest.mark.parametrize(
    ("date_from", "date_to"),
    [
        (None, "2026-01-01"),
        ("2026-01-01", None),
        ("2026-1-1", "2026-01-02"),
        ("2026-01-03", "2026-01-02"),
        ("2026-01-01", "2026-04-03"),
    ],
)
def test_invalid_periods(date_from: str | None, date_to: str | None) -> None:
    with pytest.raises(CostPeriodError):
        parse_cost_period(date_from, date_to)


def test_longest_valid_period_is_92_days() -> None:
    start, end = parse_cost_period("2026-01-01", "2026-04-02")
    assert (end - start).days + 1 == 92
