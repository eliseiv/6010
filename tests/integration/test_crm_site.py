"""Integration: service site (admin API v1.12) on real PostgreSQL — storage, revisions, pages."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.site import BODY_LIMIT, page_sha256
from tests.site_bodies import find, site_body

pytestmark = pytest.mark.asyncio

P = "/v1/admin"
ISO_Z = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z")


@pytest.fixture
def hdr(admin_headers: dict[str, str]) -> dict[str, str]:
    return {**admin_headers, "X-Admin-Actor": "crm:00000000-0000-0000-0000-000000000001"}


def journal(caplog: pytest.LogCaptureFixture, event: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "app.services.site" and record.getMessage().startswith(event + " ")
    ]


async def put_site(client: AsyncClient, hdr: dict[str, str], body: dict[str, Any]) -> Any:
    return await client.put(P + "/site", json=body, headers=hdr)


def digest(body: dict[str, Any], page: str, lang: str = "en") -> str:
    item = find(body, page, lang)
    return page_sha256(item["title"], item["content"], item["effective_date"])


async def scalar(maker: async_sessionmaker[AsyncSession], sql: str) -> Any:
    async with maker() as session:
        return await session.scalar(text(sql))


async def test_site_lifecycle(
    client: AsyncClient, hdr: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.services.site")
    capabilities = (await client.get(P + "/capabilities", headers=hdr)).json()
    assert "service_site" in capabilities["features"]
    empty = await client.get(P + "/site", headers=hdr)
    assert empty.status_code == 200
    assert empty.json() == {"revision": None, "updated_at": None, "settings": None, "pages": []}

    body = site_body(("en", "de"))
    body["support_email"] = "Support@Example.com"
    first = await put_site(client, hdr, body)
    assert first.status_code == 200, first.text
    saved = first.json()
    assert set(saved) == {"revision", "updated_at", "pages"}
    assert isinstance(saved["revision"], str) and 0 < len(saved["revision"]) <= 64
    assert ISO_Z.fullmatch(saved["updated_at"])
    assert [set(p) for p in saved["pages"]] == [{"page", "lang", "sha256", "public_url"}] * 8
    for item in saved["pages"]:
        assert item["sha256"] == digest(body, item["page"], item["lang"])

    state = (await client.get(P + "/site", headers=hdr)).json()
    assert state == {
        "revision": saved["revision"],
        "updated_at": saved["updated_at"],
        "settings": {
            "app_name": "Moviraq",
            # Kept as sent, without normalisation (§12.2).
            "support_email": "Support@Example.com",
            "default_language": "en",
            "languages": ["en", "de"],
        },
        "pages": [{k: p[k] for k in ("page", "lang", "sha256")} for p in saved["pages"]],
    }

    # Idempotent: the same body keeps revision and updated_at and writes nothing.
    repeat = await put_site(client, hdr, body)
    assert repeat.json() == saved
    assert len(journal(caplog, "crm_site_updated")) == 1

    changed_body = site_body(("en", "de"))
    changed_body["support_email"] = "Support@Example.com"
    find(changed_body, "terms")["content"] = "## 1. Terms v2"
    changed = (await put_site(client, hdr, changed_body)).json()
    assert changed["revision"] != saved["revision"]
    assert changed["updated_at"] != saved["updated_at"]
    terms = next(p for p in changed["pages"] if (p["page"], p["lang"]) == ("terms", "en"))
    assert terms["sha256"] == digest(changed_body, "terms")
    entries = journal(caplog, "crm_site_updated")
    assert len(entries) == 2
    # The change journal keeps revisions and digests, never the texts.
    assert changed["revision"] in entries[1] and terms["sha256"] in entries[1]
    assert "actor=crm:00000000-0000-0000-0000-000000000001" in entries[1]
    assert not any("Terms v2" in entry or "Moviraq" in entry for entry in entries)

    # A -> B -> A: a content-addressed revision returns to A's value, which the contract allows.
    back = (await put_site(client, hdr, body)).json()
    assert back["revision"] == saved["revision"]


async def test_invalid_put_keeps_the_previous_site(
    client: AsyncClient, hdr: dict[str, str]
) -> None:
    body = site_body()
    saved = (await put_site(client, hdr, body)).json()
    find(body, "privacy")["content"] = "contains \x00 NUL"
    rejected = await put_site(client, hdr, body)
    assert rejected.status_code == 422 and "U+0000" in rejected.json()["detail"]
    find(body, "privacy")["content"] = "ok"
    find(body, "home")["content"]["cta"] = {"label": "Get", "url": "http://apps.apple.com/x"}
    assert (await put_site(client, hdr, body)).status_code == 422
    long_actor = await client.put(
        P + "/site", json=site_body(), headers={**hdr, "X-Admin-Actor": "a" * 256}
    )
    assert long_actor.status_code == 400
    assert (await client.get(P + "/site", headers=hdr)).json()["revision"] == saved["revision"]


async def test_body_over_4_mib_is_413_and_keeps_the_site(
    client: AsyncClient,
    hdr: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    saved = (await put_site(client, hdr, site_body())).json()
    head = json.dumps(site_body(("en", "de"))).encode()[:-1] + b',"x":"'
    over = head + b"a" * (BODY_LIMIT + 1 - len(head) - 2) + b'"}'
    assert len(over) == BODY_LIMIT + 1

    async def streamed() -> AsyncIterator[bytes]:
        # Several ASGI body messages and no Content-Length: counted as read.
        for start in range(0, len(over), 1024 * 1024):
            yield over[start : start + 1024 * 1024]

    declared = await client.put(P + "/site", content=over, headers=hdr)
    assert declared.status_code == 413, declared.text
    chunked = await client.put(P + "/site", content=streamed(), headers=hdr)
    assert "content-length" not in chunked.request.headers
    assert chunked.status_code == 413, chunked.text
    assert (await client.get(P + "/site", headers=hdr)).json()["revision"] == saved["revision"]
    assert await scalar(session_factory, "SELECT count(*) FROM crm_site_pages") == 4


async def test_language_removed_with_its_pages(
    client: AsyncClient,
    hdr: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await put_site(client, hdr, site_body(("en", "de")))
    assert (await client.get("/privacy?lang=de")).headers["content-language"] == "de"
    only_english = await put_site(client, hdr, site_body(("en",)))
    assert [p["lang"] for p in only_english.json()["pages"]] == ["en"] * 4
    state = (await client.get(P + "/site", headers=hdr)).json()
    assert state["settings"]["languages"] == ["en"]
    assert {p["lang"] for p in state["pages"]} == {"en"}
    assert await scalar(session_factory, "SELECT count(*) FROM crm_site_pages") == 4
    fallback = await client.get("/privacy?lang=de")
    assert fallback.headers["content-language"] == "en"
    assert 'class="langs"' not in fallback.text


async def test_settings_change_name_and_email(
    client: AsyncClient, hdr: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.services.site")
    payload = {"app_name": "Moviraq Pro", "support_email": "help@example.org"}
    early = await client.put(P + "/site/settings", json=payload, headers=hdr)
    assert early.status_code == 409 and isinstance(early.json()["detail"], str)

    saved = (await put_site(client, hdr, site_body())).json()
    response = await client.put(P + "/site/settings", json=payload, headers=hdr)
    assert response.status_code == 200, response.text
    changed = response.json()
    assert set(changed) == {"revision", "updated_at"}
    assert ISO_Z.fullmatch(changed["updated_at"])
    assert changed["revision"] != saved["revision"]
    assert changed["updated_at"] != saved["updated_at"]
    state = (await client.get(P + "/site", headers=hdr)).json()
    assert state["revision"] == changed["revision"]
    assert state["settings"]["app_name"] == "Moviraq Pro"
    assert state["settings"]["support_email"] == "help@example.org"
    # Page fingerprints do not depend on the name or the email.
    assert [p["sha256"] for p in state["pages"]] == [p["sha256"] for p in saved["pages"]]
    again = await client.put(P + "/site/settings", json=payload, headers=hdr)
    assert again.json() == changed
    entries = journal(caplog, "crm_site_settings_updated")
    assert len(entries) == 1 and changed["revision"] in entries[0]
    assert "Moviraq Pro" not in entries[0] and "help@example.org" not in entries[0]

    support = await client.get("/support")
    assert support.headers["x-site-revision"] == changed["revision"]
    assert '<a href="mailto:help@example.org">help@example.org</a>' in support.text
    assert "Moviraq Pro" in support.text and "support@example.com" not in support.text

    invalid = await client.put(
        P + "/site/settings", json={"app_name": "X", "support_email": "nope"}, headers=hdr
    )
    assert invalid.status_code == 422 and invalid.json()["detail"].startswith("support_email")


async def test_public_pages(client: AsyncClient, hdr: dict[str, str]) -> None:
    # No admin API v1.9 legal documents here: every public page is 404 until the first PUT.
    for path in ("/", "/support", "/privacy", "/terms"):
        assert (await client.get(path)).status_code == 404
        head = await client.head(path)
        assert head.status_code == 404 and head.content == b""
    body = site_body(("en", "de"), default="de")
    saved = (await put_site(client, hdr, body)).json()
    for page in ("home", "privacy", "terms", "support"):
        path = "/" if page == "home" else f"/{page}"
        response = await client.get(path, params={"v": saved["revision"]})
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/html; charset=utf-8"
        assert response.headers["x-site-sha256"] == digest(body, page, "de")
        assert response.headers["x-site-revision"] == saved["revision"]
        assert response.headers["content-language"] == "de"
        assert response.headers["cache-control"] == "public, max-age=300"
        assert response.headers["content-security-policy"].startswith("default-src 'none'")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        english = await client.get(path, params={"lang": "en"})
        assert english.headers["x-site-sha256"] == digest(body, page, "en")
        assert english.headers["content-language"] == "en"
        head = await client.head(path)
        assert head.status_code == 200 and head.content == b""
        assert head.headers["x-site-sha256"] == response.headers["x-site-sha256"]
    unknown = await client.get("/terms?lang=fr")
    assert unknown.headers["content-language"] == "de"

    # No canonical-domain setting: public_url is built from the host the CRM called.
    urls = [
        p["public_url"]
        for p in (
            await client.put(P + "/site", json=body, headers={**hdr, "Host": "api.example.test"})
        ).json()["pages"]
    ]
    assert urls[:4] == [
        "https://api.example.test/?lang=en",
        "https://api.example.test/privacy?lang=en",
        "https://api.example.test/terms?lang=en",
        "https://api.example.test/support?lang=en",
    ]


async def test_stored_values_are_escaped(client: AsyncClient, hdr: dict[str, str]) -> None:
    payload = '<script>alert("x")</script>'
    body = site_body()
    body["app_name"] = payload
    body["languages"][0]["name"] = payload
    body["languages"][0]["labels"]["nav_home"] = payload
    home = find(body, "home")
    home["title"] = payload
    home["content"]["hero"] = {"title": payload, "subtitle": payload}
    home["content"]["faq"] = [{"question": payload, "answer": payload}]
    find(body, "support")["content"] = (
        f"{payload} {{{{support_email}}}} [x](javascript:alert(1)) ![i](data:image/png;base64,AA)"
    )
    assert (await put_site(client, hdr, body)).status_code == 200
    for path in ("/", "/support"):
        html = (await client.get(path)).text
        assert "<script" not in html and "javascript:" not in html and "<img" not in html
        assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in html
    assert '<a href="mailto:support@example.com">' in (await client.get("/support")).text
