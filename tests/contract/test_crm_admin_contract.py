"""Every CRM-facing response, validated the way Broad CRM validates it.

The models in ``crm_schemas`` are a verbatim snapshot of the CRM (commit ``5d0cf97b``). Beyond
``model_validate`` each check pins the exact field difference in both directions: fields this
backend sends that the CRM ignores (``extra``) and CRM fields this backend does not send
(``absent``). A renamed field would otherwise hide behind a schema default.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel

from app.models.provider_usage import ProviderUsage
from tests.contract.crm_schemas import backend_costs as costs
from tests.contract.crm_schemas import backend_economics as economics
from tests.contract.crm_schemas import backend_user as users
from tests.contract.crm_schemas import credentials as crm_credentials

pytestmark = pytest.mark.asyncio

P = "/v1/admin"

# Every feature name the pinned CRM reads (backend + frontend), besides domain `media.*` ones.
CRM_FEATURES = {
    "products.read",
    "products.write_tokens",
    "products.write_archived",
    "products.write_default",
    "products.create",
    "products.delete",
    "pricing.read",
    "pricing.write_tokens",
    "settings.write",
    "requests.costs",
    "promo_codes.read",
    "promo_codes.write",
    "promo_codes.custom_credits",
    "credentials.read",
    "credentials.write",
    "docs.basic_auth",
    "route_aliases",
    "legal_documents",
    "service_site",
}


def check(
    schema: type[BaseModel],
    raw: dict[str, Any],
    *,
    extra: frozenset[str] = frozenset(),
    absent: frozenset[str] = frozenset(),
) -> Any:
    fields = {field.alias or name for name, field in schema.model_fields.items()}
    assert set(raw) - fields == set(extra), f"{schema.__name__}: fields the CRM does not know"
    assert fields - set(raw) <= set(absent), f"{schema.__name__}: CRM fields not sent"
    return schema.model_validate(raw)


async def get(client, headers, path: str, **params: Any) -> dict[str, Any]:
    response = await client.get(P + path, params=params, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


async def test_capabilities(client, admin_headers) -> None:
    raw = await get(client, admin_headers, "/capabilities")
    parsed = check(economics.BackendEconomicsCapabilities, raw)
    assert set(parsed.features) <= CRM_FEATURES
    assert len(parsed.features) == len(set(parsed.features))
    assert crm_credentials.features_of(raw) == frozenset(parsed.features)
    # Only what exists: no catalogue, no tariffs, no per-user request history, no v1.9 legal
    # documents; the service site (admin API v1.12) is served.
    assert set(parsed.features) == {
        "settings.write",
        "credentials.read",
        "credentials.write",
        "service_site",
    }


async def test_users_surface_is_honestly_empty(client, admin_headers) -> None:
    page = await get(client, admin_headers, "/users", limit=100, offset=0, search="x", is_paid=True)
    assert page == {"total": 0, "items": []}
    stats = check(
        users.BackendUsersStats,
        await get(client, admin_headers, "/stats"),
        absent=frozenset({"cr_percent"}),  # computed by the CRM
    )
    assert (stats.users_total, stats.paid_users, stats.payments_sum_usd) == (0, 0, 0)

    user = uuid.uuid4()
    for path in ("", "/payments", "/requests"):
        missing = await client.get(f"{P}/users/{user}{path}", headers=admin_headers)
        assert missing.status_code == 404 and isinstance(missing.json()["detail"], str)
    tokens = users.AddBackendUserTokensRequest(amount=5)
    grant = users.GrantBackendUserSubscriptionRequest(
        product_id="p", expires_in_days=30, grant_id="g"
    )
    for path, body in (("tokens", tokens), ("subscription", grant)):
        refused = await client.post(
            f"{P}/users/{user}/{path}", json=body.model_dump(mode="json"), headers=admin_headers
        )
        assert refused.status_code == 404 and isinstance(refused.json()["detail"], str)


async def test_products_and_pricing_are_empty_and_reject_writes(client, admin_headers) -> None:
    # Prefix detection of the CRM: GET {P}/products must answer 200.
    for params in ({}, {"scope": "grantable"}, {"scope": "all"}):
        assert await get(client, admin_headers, "/products", **params) == {"items": []}
    assert await get(client, admin_headers, "/pricing") == {"items": []}

    create = economics.CreateBackendProductRequest(
        product_id="contract.pack", name="Pack", purchase_kind="one_time", tokens=10
    )
    patch = economics.UpdateBackendProductRequest(tokens=11)
    tariff = economics.UpdateBackendTariffRequest(tokens=3)
    for response in (
        await client.post(
            P + "/products",
            json=create.model_dump(mode="json", exclude_none=True),
            headers=admin_headers,
        ),
        await client.patch(
            P + "/products/contract.pack",
            json=patch.model_dump(mode="json", exclude_none=True),
            headers=admin_headers,
        ),
        await client.delete(P + "/products/contract.pack", headers=admin_headers),
        await client.patch(
            P + "/pricing/chat", json=tariff.model_dump(mode="json"), headers=admin_headers
        ),
    ):
        assert response.status_code == 400, response.text
        assert isinstance(response.json()["detail"], str) and response.json()["detail"]
    assert await get(client, admin_headers, "/products", scope="all") == {"items": []}


async def test_settings(client, admin_headers) -> None:
    items = (await get(client, admin_headers, "/settings"))["items"]
    optional = frozenset({"options", "constraints"})
    assert {item["setting_id"] for item in items} == {
        "openai_model",
        "max_output_tokens",
        "context_token_budget",
        "history_message_limit",
    }
    for item in items:
        parsed = check(economics.BackendSetting, item, absent=optional)
        assert parsed.type in ("enum", "string") and parsed.updated_at is None
        if parsed.type == "enum":
            assert parsed.options and parsed.value in {o.value for o in parsed.options}
            for option in item["options"]:
                check(economics.BackendSettingOption, option)
        else:
            check(
                economics.BackendSettingConstraints,
                item["constraints"],
                absent=frozenset({"min_items", "max_items"}),
            )

    editable = next(item for item in items if item["setting_id"] == "history_message_limit")
    patch = economics.UpdateBackendSettingRequest(value="7")
    updated = await client.patch(
        f"{P}/settings/history_message_limit",
        json=patch.model_dump(mode="json", exclude_none=True),
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    parsed = check(economics.BackendSettingUpdateResponse, updated.json(), absent=optional)
    assert (parsed.previous_value, parsed.value, parsed.changed) == (editable["value"], "7", True)
    assert parsed.updated_at is not None and parsed.effective_after_seconds == 0

    # The CRM sends the version it saw; a stale one is a 409.
    stale = economics.UpdateBackendSettingRequest(
        value="9", if_updated_at=datetime(2020, 1, 1, tzinfo=UTC)
    )
    conflict = await client.patch(
        f"{P}/settings/history_message_limit",
        json=stale.model_dump(mode="json", exclude_none=True),
        headers=admin_headers,
    )
    assert conflict.status_code == 409 and isinstance(conflict.json()["detail"], str)
    fresh = economics.UpdateBackendSettingRequest(value="9", if_updated_at=parsed.updated_at)
    accepted = await client.patch(
        f"{P}/settings/history_message_limit",
        json=fresh.model_dump(mode="json", exclude_none=True),
        headers=admin_headers,
    )
    assert accepted.status_code == 200, accepted.text


async def test_daily_costs(client, admin_headers, db_session) -> None:
    day = datetime(2026, 1, 2, 12, tzinfo=UTC)

    def row(provider: str, cost: str | None, tokens: int | None) -> ProviderUsage:
        return ProviderUsage(
            provider=provider,
            operation="chat.completions",
            outcome="ok",
            total_tokens=tokens,
            cost_usd=None if cost is None else Decimal(cost),
            created_at=day,
        )

    db_session.add_all([row("openai", "0.25", 100), row("p_unknown", None, None)])
    await db_session.commit()

    raw = await get(
        client,
        admin_headers,
        "/costs/daily",
        date_from="2026-01-02",
        date_to="2026-01-02",
        limit=1000,
        offset=0,
    )
    assert set(raw) == {"total", "items"}
    page = costs.BackendDailyCostsPage.model_validate(raw)
    assert page.total == 2
    for item in raw["items"]:
        check(costs.BackendDailyCostItem, item)
    spend = {item.provider: (item.spend_usd, item.requests, item.tokens) for item in page.items}
    # null is "not measured", never zero
    assert spend == {"openai": (0.25, 1, 100), "p_unknown": (None, 1, None)}


def crm_credential_item(item: dict[str, Any]) -> economics.BackendCredentialItem:
    """``BackendCredentialsService._item`` of the CRM for a credential without a binding."""
    return economics.BackendCredentialItem(
        credential_id=str(item["credential_id"]),
        label=crm_credentials._opt_str(item.get("label")) or item["credential_id"],
        group=crm_credentials._opt_str(item.get("group")),
        description=crm_credentials._opt_str(item.get("description")),
        configured=item.get("configured") is True,
        source=crm_credentials._opt_str(item.get("source")) or "unset",
        fingerprint=crm_credentials._opt_str(item.get("fingerprint")),
        updated_at=crm_credentials._parse_time(item.get("updated_at")),
        binding=None,
        drift=False,
        supported=True,
    )


async def test_credentials(client, admin_headers) -> None:
    transit = {
        "credential_id",
        "label",
        "group",
        "description",
        "configured",
        "source",
        "fingerprint",
        "updated_at",
    }
    credential_id = "openai.api_key"
    raw = await get(client, admin_headers, "/credentials")
    assert set(raw) == {"items"}
    items = crm_credentials.credential_items(raw)
    # The analytics relay credentials (ADR-258) come from the CRM only: no `.env` fallback.
    assert [item["credential_id"] for item in items] == [
        credential_id,
        "analytics.relay_token",
        "analytics.relay_path",
    ]
    for item in items:
        assert set(item) == transit | {"constraints"}
        expected = ("env", True) if item["credential_id"] == credential_id else ("unset", False)
        assert (item["source"], item["configured"]) == expected
        crm_credential_item(item)

    # The CRM writes a value, then confirms it by fingerprint only.
    value = "sk-contract-" + uuid.uuid4().hex
    written = await client.patch(
        f"{P}/credentials/{credential_id}", json={"value": value}, headers=admin_headers
    )
    assert written.status_code == 200, written.text
    assert value not in written.text
    assert crm_credentials.verify_window(written.json()) == 0
    after = crm_credentials.find_item(
        await get(client, admin_headers, "/credentials"), credential_id
    )
    assert after is not None and crm_credentials.instance_matches(after, value)
    assert crm_credential_item(after).updated_at is not None

    # "disabled" is an overlay holding an empty value.
    await client.patch(
        f"{P}/credentials/{credential_id}", json={"value": ""}, headers=admin_headers
    )
    after = crm_credentials.find_item(
        await get(client, admin_headers, "/credentials"), credential_id
    )
    assert after is not None and crm_credentials.instance_matches(after, "")

    # "from .env" removes the overlay.
    reset = await client.patch(
        f"{P}/credentials/{credential_id}", json={"value": None}, headers=admin_headers
    )
    assert reset.status_code == 200 and reset.json()["source"] == "env"
    assert not crm_credentials.instance_matches(reset.json(), value)


async def test_errors_carry_a_string_detail(client, admin_headers) -> None:
    """The CRM relays ``detail`` of a 400/404/409 to the operator verbatim."""
    for response in (
        await client.patch(P + "/settings/unknown", json={"value": 1}, headers=admin_headers),
        await client.patch(
            P + "/settings/openai_model", json={"value": "no-such-model"}, headers=admin_headers
        ),
        await client.patch(P + "/settings/openai_model", json={}, headers=admin_headers),
        await client.patch(
            P + "/credentials/anthropic.api_key", json={"value": "x"}, headers=admin_headers
        ),
        await client.patch(
            P + "/credentials/openai.api_key", json={"value": "a b"}, headers=admin_headers
        ),
        await client.get(P + "/costs/daily?date_from=bad&date_to=bad", headers=admin_headers),
        await client.get(P + "/costs/daily", headers=admin_headers),
        await client.get(
            P + "/costs/daily?date_from=2026-01-01&date_to=2026-04-03", headers=admin_headers
        ),
        await client.get(P + "/users?limit=101", headers=admin_headers),
        await client.get(P + "/products?scope=bogus", headers=admin_headers),
    ):
        assert response.status_code == 400, response.text
        assert isinstance(response.json()["detail"], str) and response.json()["detail"]
