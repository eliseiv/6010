"""CRM Admin API behaviour: auth, cost accounting of every OpenAI call, live settings and key.

OpenAI is never called for real: the real LLMClient runs and respx intercepts the
HTTP request, so the usage rows are produced by the production code path.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import respx
from sqlalchemy import select

from app.core.config import get_settings
from app.models.provider_usage import ProviderUsage

pytestmark = pytest.mark.asyncio

P = "/v1/admin"
_OPENAI_URL = "https://api.openai.com/v1/chat/completions"

ADMIN_PATHS = (
    ("GET", "/capabilities"),
    ("GET", "/users"),
    ("GET", "/stats"),
    ("GET", "/products"),
    ("GET", "/pricing"),
    ("GET", "/settings"),
    ("GET", "/credentials"),
    ("GET", "/costs/daily?date_from=2026-01-01&date_to=2026-01-02"),
    ("PATCH", "/settings/openai_model"),
    ("PATCH", "/credentials/openai.api_key"),
    ("POST", "/products"),
    ("GET", "/site"),
    ("PUT", "/site"),
    ("PUT", "/site/settings"),
)


def _openai_response(
    *,
    model: str = "gpt-4o-mini-2024-07-18",
    content: str = "OK",
    prompt_tokens: int = 1000,
    cached_tokens: int = 200,
    completion_tokens: int = 500,
    service_tier: str | None = "default",
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": model,
            "service_tier": service_tier,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "prompt_tokens_details": {"cached_tokens": cached_tokens},
            },
        },
    )


async def _chat(client, auth_headers, ingest, message: str = "What was decided?"):
    transcription_id, _ = await ingest("Meeting transcription text.", language="en")
    response = await client.post(
        "/api/chat/messages",
        headers=auth_headers,
        json={"transcription_id": transcription_id, "message": message},
    )
    return transcription_id, response


async def _usage(db_session) -> list[ProviderUsage]:
    return list(await db_session.scalars(select(ProviderUsage).order_by(ProviderUsage.created_at)))


async def _today_costs(client, admin_headers) -> list[dict]:
    today = datetime.now(UTC).date().isoformat()
    response = await client.get(
        f"{P}/costs/daily", params={"date_from": today, "date_to": today}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch) -> None:
    from app.services import llm as llm_module

    async def _fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(llm_module.asyncio, "sleep", _fake_sleep)


# --- Auth --------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), ADMIN_PATHS)
async def test_admin_requires_key(client, auth_headers, method, path) -> None:
    for headers in ({}, {"X-Admin-Key": "wrong"}, {"X-Admin-Key": ""}, auth_headers):
        response = await client.request(method, P + path, headers=headers, json={})
        assert response.status_code == 401, (method, path, headers)
        assert response.json() == {"detail": "Invalid admin key"}


async def test_admin_fails_closed_without_secret(client, app, admin_headers) -> None:
    closed = get_settings().model_copy(update={"ADMIN_API_SECRET": ""})
    app.dependency_overrides[get_settings] = lambda: closed
    for headers in (admin_headers, {"X-Admin-Key": ""}, {}):
        response = await client.get(P + "/capabilities", headers=headers)
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid admin key"}


async def test_public_api_key_is_not_an_admin_key(client, admin_headers) -> None:
    response = await client.post(
        "/api/transcriptions",
        headers={"X-API-Key": admin_headers["X-Admin-Key"]},
        json={"full_text": "x"},
    )
    assert response.status_code == 401


async def test_credentials_write_needs_encryption_key(client, app, admin_headers) -> None:
    plain = get_settings().model_copy(update={"CREDENTIALS_ENCRYPTION_KEY": ""})
    app.dependency_overrides[get_settings] = lambda: plain
    features = (await client.get(P + "/capabilities", headers=admin_headers)).json()["features"]
    assert "credentials.read" in features and "credentials.write" not in features
    refused = await client.patch(
        P + "/credentials/openai.api_key", json={"value": "sk-new"}, headers=admin_headers
    )
    assert refused.status_code == 503 and isinstance(refused.json()["detail"], str)


# --- Every OpenAI call is costed ------------------------------------------------


@respx.mock
async def test_successful_call_is_costed(client, auth_headers, admin_headers, ingest, db_session):
    respx.post(_OPENAI_URL).mock(return_value=_openai_response())
    transcription_id, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 201, response.text

    (row,) = await _usage(db_session)
    assert (row.provider, row.operation, row.outcome) == ("openai", "chat.completions", "ok")
    assert row.model == "gpt-4o-mini-2024-07-18"
    assert str(row.transcription_id) == transcription_id
    assert (row.input_tokens, row.cached_input_tokens, row.output_tokens, row.total_tokens) == (
        1000,
        200,
        500,
        1500,
    )
    # gpt-4o-mini: 800 * 0.15 + 200 * 0.075 + 500 * 0.60 USD per 1M tokens.
    assert row.cost_usd == Decimal("0.00043500")

    assert await _today_costs(client, admin_headers) == [
        {
            "date": datetime.now(UTC).date().isoformat(),
            "provider": "openai",
            "spend_usd": 0.000435,
            "requests": 1,
            "tokens": 1500.0,
        }
    ]


@respx.mock
async def test_billed_but_empty_answer_is_costed(client, auth_headers, ingest, db_session):
    respx.post(_OPENAI_URL).mock(return_value=_openai_response(content="   "))
    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 502

    (row,) = await _usage(db_session)
    assert row.outcome == "ok" and row.cost_usd == Decimal("0.00043500")


@respx.mock
async def test_rejected_calls_cost_nothing_and_retry_is_counted(
    client, auth_headers, admin_headers, ingest, db_session
):
    respx.post(_OPENAI_URL).mock(
        side_effect=[
            httpx.Response(500, json={"error": {"message": "boom"}}),
            _openai_response(),
        ]
    )
    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 201, response.text

    rows = await _usage(db_session)
    assert sorted((row.outcome, row.cost_usd, row.total_tokens) for row in rows) == [
        ("ok", Decimal("0.00043500"), 1500),
        ("rejected", Decimal("0"), 0),
    ]
    (day,) = await _today_costs(client, admin_headers)
    assert (day["spend_usd"], day["requests"], day["tokens"]) == (0.000435, 2, 1500.0)


@respx.mock
async def test_timeout_after_send_is_unmeasured_not_zero(
    client, auth_headers, admin_headers, ingest, db_session
):
    respx.post(_OPENAI_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 504

    rows = await _usage(db_session)
    assert [(row.outcome, row.cost_usd, row.total_tokens) for row in rows] == [
        ("unknown", None, None),
        ("unknown", None, None),
    ]
    (day,) = await _today_costs(client, admin_headers)
    assert (day["spend_usd"], day["requests"], day["tokens"]) == (None, 2, None)


@respx.mock
async def test_request_that_never_left_is_not_a_call(client, auth_headers, ingest, db_session):
    respx.post(_OPENAI_URL).mock(side_effect=httpx.ConnectError("no route"))
    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 502
    assert await _usage(db_session) == []


@respx.mock
async def test_unpriced_model_and_tier_stay_unmeasured(
    client, auth_headers, admin_headers, ingest, db_session
):
    respx.post(_OPENAI_URL).mock(
        side_effect=[
            _openai_response(model="some-future-model"),
            _openai_response(service_tier="flex"),
        ]
    )
    await _chat(client, auth_headers, ingest)
    await _chat(client, auth_headers, ingest)

    rows = await _usage(db_session)
    assert [row.cost_usd for row in rows] == [None, None]
    assert [row.total_tokens for row in rows] == [1500, 1500]
    (day,) = await _today_costs(client, admin_headers)
    # Tokens were measured, the price was not: the sum is null, never a partial number.
    assert (day["spend_usd"], day["requests"], day["tokens"]) == (None, 2, 3000.0)


async def test_daily_costs_period_order_and_paging(client, admin_headers, db_session) -> None:
    def row(provider: str, when: datetime, cost: str) -> ProviderUsage:
        return ProviderUsage(
            provider=provider,
            operation="chat.completions",
            outcome="ok",
            total_tokens=10,
            cost_usd=Decimal(cost),
            created_at=when,
        )

    db_session.add_all(
        [
            row("openai", datetime(2026, 3, 1, 23, 59, 59, tzinfo=UTC), "1"),
            row("openai", datetime(2026, 3, 2, 0, 0, 0, tzinfo=UTC), "2"),
            row("openai", datetime(2026, 3, 2, 23, 59, 59, tzinfo=UTC), "3"),
            row("anthropic", datetime(2026, 3, 2, 12, tzinfo=UTC), "4"),
            row("openai", datetime(2026, 3, 3, 0, 0, 0, tzinfo=UTC), "5"),
        ]
    )
    await db_session.commit()

    async def page(**params):
        response = await client.get(f"{P}/costs/daily", params=params, headers=admin_headers)
        assert response.status_code == 200, response.text
        return response.json()

    full = await page(date_from="2026-03-01", date_to="2026-03-02")
    assert full["total"] == 3
    assert [(i["date"], i["provider"], i["spend_usd"], i["requests"]) for i in full["items"]] == [
        ("2026-03-01", "openai", 1.0, 1),
        ("2026-03-02", "anthropic", 4.0, 1),
        ("2026-03-02", "openai", 5.0, 2),
    ]
    paged = await page(date_from="2026-03-01", date_to="2026-03-02", limit=1, offset=2)
    assert paged["total"] == 3 and paged["items"] == full["items"][2:]
    # 92 days inclusive is the maximum; a day without calls has no row (a measured zero).
    assert (await page(date_from="2026-03-04", date_to="2026-06-03")) == {"total": 0, "items": []}


# --- Settings and the key are honoured by the running code ----------------------


@respx.mock
async def test_changed_settings_reach_the_next_openai_request(
    client, auth_headers, admin_headers, ingest
):
    route = respx.post(_OPENAI_URL).mock(return_value=_openai_response())
    for setting_id, value in (("openai_model", "gpt-4.1-mini"), ("max_output_tokens", "321")):
        patched = await client.patch(
            f"{P}/settings/{setting_id}", json={"value": value}, headers=admin_headers
        )
        assert patched.status_code == 200, patched.text

    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 201, response.text
    body = json.loads(route.calls.last.request.content)
    assert (body["model"], body["max_tokens"]) == ("gpt-4.1-mini", 321)

    listed = (await client.get(P + "/settings", headers=admin_headers)).json()["items"]
    values = {item["setting_id"]: item["value"] for item in listed}
    assert (values["openai_model"], values["max_output_tokens"]) == ("gpt-4.1-mini", "321")


@respx.mock
async def test_history_limit_and_budget_overrides_apply(
    client, auth_headers, admin_headers, ingest
):
    route = respx.post(_OPENAI_URL).mock(return_value=_openai_response(content="answer"))
    transcription_id, _ = await ingest("Short text.", language="en")

    async def ask(message: str) -> httpx.Response:
        return await client.post(
            "/api/chat/messages",
            headers=auth_headers,
            json={"transcription_id": transcription_id, "message": message},
        )

    for index in range(3):
        assert (await ask(f"question {index}")).status_code == 201
    await client.patch(
        P + "/settings/history_message_limit", json={"value": 1}, headers=admin_headers
    )
    assert (await ask("last question")).status_code == 201
    sent = json.loads(route.calls.last.request.content)["messages"]
    assert "question 0" not in json.dumps(sent) and "question 1" not in json.dumps(sent)

    long_id, _ = await ingest("word " * 3000, language="en")
    await client.patch(
        P + "/settings/context_token_budget", json={"value": "1000"}, headers=admin_headers
    )
    too_long = await client.post(
        "/api/chat/messages",
        headers=auth_headers,
        json={"transcription_id": long_id, "message": "summarise"},
    )
    assert too_long.status_code in (201, 413)
    if too_long.status_code == 201:
        assert too_long.json()["context_truncated"] is True


async def test_setting_bounds_are_enforced(client, admin_headers) -> None:
    for setting_id, value in (
        ("max_output_tokens", "0"),
        ("max_output_tokens", "16385"),
        ("max_output_tokens", "abc"),
        ("max_output_tokens", True),
        ("context_token_budget", "999"),
        ("history_message_limit", "201"),
        ("openai_model", "gpt-5"),
    ):
        refused = await client.patch(
            f"{P}/settings/{setting_id}", json={"value": value}, headers=admin_headers
        )
        assert refused.status_code == 400, (setting_id, value, refused.text)

    # Budget and answer together must fit the model context window.
    ok = await client.patch(
        P + "/settings/context_token_budget", json={"value": "126000"}, headers=admin_headers
    )
    assert ok.status_code == 200, ok.text
    refused = await client.patch(
        P + "/settings/max_output_tokens", json={"value": "2001"}, headers=admin_headers
    )
    assert refused.status_code == 400 and "128000" in refused.json()["detail"]

    same = await client.patch(
        P + "/settings/context_token_budget", json={"value": 126000}, headers=admin_headers
    )
    assert same.status_code == 200 and same.json()["changed"] is False


@respx.mock
async def test_crm_written_key_is_used_and_reset_restores_env(
    client, auth_headers, admin_headers, ingest
):
    route = respx.post(_OPENAI_URL).mock(return_value=_openai_response())
    new_key = "sk-crm-" + uuid.uuid4().hex

    async def patch(value: str | None) -> None:
        response = await client.patch(
            P + "/credentials/openai.api_key", json={"value": value}, headers=admin_headers
        )
        assert response.status_code == 200, response.text
        assert new_key not in response.text

    await patch(new_key)
    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 201
    assert route.calls.last.request.headers["authorization"] == f"Bearer {new_key}"

    # Disabled: no request leaves the service.
    await patch("")
    calls = route.call_count
    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 502 and route.call_count == calls

    await patch(None)
    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 201
    env_key = get_settings().OPENAI_API_KEY
    assert route.calls.last.request.headers["authorization"] == f"Bearer {env_key}"


@respx.mock
async def test_unreadable_stored_key_disables_calls_instead_of_using_env(
    client, app, auth_headers, admin_headers, ingest
):
    route = respx.post(_OPENAI_URL).mock(return_value=_openai_response())
    written = await client.patch(
        P + "/credentials/openai.api_key", json={"value": "sk-crm-value"}, headers=admin_headers
    )
    assert written.status_code == 200
    rotated = get_settings().model_copy(update={"CREDENTIALS_ENCRYPTION_KEY": ""})
    app.dependency_overrides[get_settings] = lambda: rotated

    _, response = await _chat(client, auth_headers, ingest)
    assert response.status_code == 502 and not route.called
