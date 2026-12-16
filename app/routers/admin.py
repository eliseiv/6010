"""Broad CRM Admin API (/v1/admin, X-Admin-Key).

This service has no user accounts, wallet, products or payment channel: those
parts of the contract answer with empty lists and reject writes. What it does
have is exposed for real: runtime settings, the OpenAI key and daily API spend.
Errors use the contract's {"detail": ...} body, not the public API envelope.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from app.core.security import require_admin_key
from app.dependencies import SessionDep, SettingsDep
from app.services import analytics_relay, credentials, runtime_config
from app.services.provider_costs import CostPeriodError, daily_costs, parse_cost_period

NO_USERS = "This service has no user accounts"
NO_PRODUCTS = "This service has no product catalogue and no payment channel"
NO_PRICING = "This service has no token wallet: requests are not charged, there are no tariffs"


class AdminRoute(APIRoute):
    """Maps validation errors to the contract's 400 and forbids caching."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except RequestValidationError as exc:
                raise HTTPException(400, detail="Invalid request parameters") from exc
            response.headers["Cache-Control"] = "no-store"
            return response

        return handler


router = APIRouter(
    prefix="/v1/admin",
    tags=["crm-admin"],
    dependencies=[Depends(require_admin_key)],
    route_class=AdminRoute,
)

Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
Actor = Annotated[str | None, Header(alias="X-Admin-Actor", max_length=255)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SettingPatch(_Strict):
    value: Any = Field(...)
    if_updated_at: datetime | None = None


class CredentialPatch(_Strict):
    value: str | None = Field(...)


async def _features(request: Request, session: SessionDep, settings: SettingsDep) -> list[str]:
    # service_site: GET/PUT /v1/admin/site, PUT /v1/admin/site/settings and the public pages
    # /, /privacy, /terms, /support (admin API v1.12, app/routers/site.py).
    features = ["settings.write", "credentials.read", "service_site"]
    if credentials.encryption_configured(settings):
        features.append("credentials.write")
    # ADR-258 §2: the CRM shows the relay as delivered only by this feature.
    if await analytics_relay.advertised(session, settings, request.app.router.routes):
        features.append("analytics_relay")
    return features


@router.get("/capabilities")
async def capabilities(
    request: Request, session: SessionDep, settings: SettingsDep
) -> dict[str, Any]:
    # Only what this instance really implements: the CRM gates its controls on this list.
    return {
        "contract_version": 1,
        "features": await _features(request, session, settings),
        "limits": {},
        "cache_effective_after_seconds": 0,
    }


# --- Users: the service records no user or device identity ---


@router.get("/users")
async def users(
    limit: Limit = 100,
    offset: Offset = 0,
    search: Annotated[str | None, Query(max_length=255)] = None,
    date_from: str | None = None,
    date_to: str | None = None,
    is_paid: bool | None = None,
) -> dict[str, Any]:
    return {"total": 0, "items": []}


@router.get("/stats")
async def stats(date_from: str | None = None, date_to: str | None = None) -> dict[str, Any]:
    return {"users_total": 0, "paid_users": 0, "payments_sum_usd": 0}


@router.get("/users/{user_id}")
@router.get("/users/{user_id}/payments")
@router.get("/users/{user_id}/requests")
@router.post("/users/{user_id}/tokens")
@router.post("/users/{user_id}/subscription")
async def user_not_found(user_id: str) -> None:
    raise HTTPException(404, detail=NO_USERS)


# --- Products and pricing: nothing is sold and nothing is charged ---


@router.get("/products")
async def products(scope: Literal["grantable", "all"] = "grantable") -> dict[str, Any]:
    return {"items": []}


@router.post("/products")
async def create_product() -> None:
    raise HTTPException(400, detail=NO_PRODUCTS)


@router.patch("/products/{product_id}")
@router.delete("/products/{product_id}")
async def write_product(product_id: str) -> None:
    raise HTTPException(400, detail=NO_PRODUCTS)


@router.get("/pricing")
async def pricing() -> dict[str, Any]:
    return {"items": []}


@router.patch("/pricing/{tariff_id}")
async def update_pricing(tariff_id: str) -> None:
    raise HTTPException(400, detail=NO_PRICING)


# --- Settings ---


@router.get("/settings")
async def list_settings(session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    return {"items": await runtime_config.list_settings(session, settings)}


@router.patch("/settings/{setting_id}")
async def update_setting(
    setting_id: str,
    body: SettingPatch,
    session: SessionDep,
    settings: SettingsDep,
    actor: Actor = None,
) -> dict[str, Any]:
    try:
        return await runtime_config.patch_setting(
            session,
            settings,
            setting_id,
            body.value,
            if_updated_at=body.if_updated_at,
            actor=actor,
        )
    except runtime_config.UnknownSettingError as exc:
        raise HTTPException(400, detail="Unknown setting") from exc
    except runtime_config.SettingValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except runtime_config.SettingConflictError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


# --- Credentials ---


@router.get("/credentials")
async def list_credentials(session: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    return {"items": await credentials.describe(session, settings)}


@router.patch("/credentials/{credential_id}")
async def update_credential(
    credential_id: str,
    body: CredentialPatch,
    session: SessionDep,
    settings: SettingsDep,
    actor: Actor = None,
) -> dict[str, Any]:
    try:
        return await credentials.update(session, settings, credential_id, body.value, actor=actor)
    except credentials.UnknownCredentialError as exc:
        raise HTTPException(400, detail="Unknown credential") from exc
    except credentials.CredentialValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except credentials.CredentialUnavailableError as exc:
        raise HTTPException(503, detail="Credential storage is not configured") from exc


# --- Costs ---


@router.get("/costs/daily")
async def costs_daily(
    session: SessionDep,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
    offset: Offset = 0,
) -> dict[str, Any]:
    try:
        start, end = parse_cost_period(date_from, date_to)
    except CostPeriodError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return await daily_costs(session, date_from=start, date_to=end, limit=limit, offset=offset)
