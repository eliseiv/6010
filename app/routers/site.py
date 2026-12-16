"""Service site published from CRM (admin API v1.12): admin writes and public pages.

Admin (X-Admin-Key, as the rest of /v1/admin): ``GET``/``PUT /v1/admin/site`` and
``PUT /v1/admin/site/settings``. Public, without a key: ``GET``/``HEAD`` ``/``, ``/privacy``,
``/terms``, ``/support``. This service never implemented the v1.9 legal documents, so until the
first ``PUT /v1/admin/site`` every public page is ``404``.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse

from app.core.security import require_admin_key
from app.dependencies import SessionDep
from app.routers.admin import Actor, AdminRoute
from app.services import site
from app.services.site_render import CSP, render_page

admin_router = APIRouter(
    prefix="/v1/admin/site",
    tags=["crm-admin"],
    dependencies=[Depends(require_admin_key)],
    route_class=AdminRoute,
)
# HTML pages for people, not API operations: kept out of the OpenAPI document.
public_router = APIRouter(include_in_schema=False)

_SITE_BODY: dict[str, Any] = {
    "requestBody": {"required": True, "content": {"application/json": {}}}
}


async def _read_body(request: Request, limit: int) -> bytes:
    """The request body, ``413`` past ``limit`` bytes; counted as read, so chunked is bounded."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, detail=f"Request body exceeds {limit} bytes")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, detail=f"Request body exceeds {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


@admin_router.get("")
async def get_site(session: SessionDep) -> dict[str, Any]:
    return await site.state(session)


@admin_router.put("", openapi_extra=_SITE_BODY)
async def put_site(request: Request, session: SessionDep, actor: Actor = None) -> dict[str, Any]:
    try:
        parsed = site.parse_site(await _read_body(request, site.BODY_LIMIT))
    except site.SiteError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    saved = await site.put(session, parsed, actor)
    await session.commit()
    # The CRM calls the instance by its public host; there is no canonical-domain setting.
    base = f"https://{request.url.netloc}"
    return {
        "revision": saved.revision,
        "updated_at": site.iso(saved.updated_at),
        "pages": [
            {
                "page": page.page,
                "lang": page.lang,
                "sha256": page.sha256,
                "public_url": base + site.public_path(page.page, page.lang),
            }
            for page in parsed.pages
        ],
    }


@admin_router.put("/settings", openapi_extra=_SITE_BODY)
async def put_site_settings(
    request: Request, session: SessionDep, actor: Actor = None
) -> dict[str, Any]:
    # The service has no general body limit; the site cap bounds this small body as well.
    try:
        app_name, support_email = site.parse_settings(await _read_body(request, site.BODY_LIMIT))
    except site.SiteError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    saved = await site.put_settings(session, app_name, support_email, actor)
    if saved is None:
        raise HTTPException(409, detail="Site is not published yet")
    await session.commit()
    return {"revision": saved.revision, "updated_at": site.iso(saved.updated_at)}


# --- Public pages -----------------------------------------------------------------------------


def _not_found(request: Request) -> Response:
    body = b"" if request.method == "HEAD" else b"Not found"
    return PlainTextResponse(body, status_code=404)


async def _page(request: Request, page: str, session: SessionDep) -> Response:
    settings = await site.load_settings(session)
    if settings is None:
        return _not_found(request)
    lang = request.query_params.get("lang")
    if lang not in settings.codes:
        lang = settings.default_language
    record = await site.load_page(session, page, lang)
    if record is None:
        return _not_found(request)
    # No canonical domain is configured: hreflang links stay relative (never from Host).
    body = render_page(settings, record, base_url="", year=dt.datetime.now(dt.UTC).year).encode()
    headers = {
        "X-Site-Sha256": record.sha256,
        "X-Site-Revision": settings.revision,
        "Content-Language": lang,
        "Cache-Control": "public, max-age=300",
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(body))
        body = b""
    return Response(body, media_type="text/html; charset=utf-8", headers=headers)


@public_router.get("/")
@public_router.head("/")
async def home(request: Request, session: SessionDep) -> Response:
    return await _page(request, "home", session)


@public_router.get("/privacy")
@public_router.head("/privacy")
async def privacy(request: Request, session: SessionDep) -> Response:
    return await _page(request, "privacy", session)


@public_router.get("/terms")
@public_router.head("/terms")
async def terms(request: Request, session: SessionDep) -> Response:
    return await _page(request, "terms", session)


@public_router.get("/support")
@public_router.head("/support")
async def support(request: Request, session: SessionDep) -> Response:
    return await _page(request, "support", session)
