"""HTTP surface of the service site (admin API v1.12) without a database: storage is faked."""

from __future__ import annotations

import datetime as dt
import json
import os
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db.session import get_db_session
from app.services import site
from app.services.site import Page, Settings, parse_site
from app.services.site_render import CSP
from tests.site_bodies import find, site_body

# tests/conftest.py sets ADMIN_API_SECRET before any app module is imported.
H = {"X-Admin-Key": os.environ["ADMIN_API_SECRET"], "X-Admin-Actor": "crm:test"}
UPDATED = dt.datetime(2026, 12, 14, 10, 0, tzinfo=dt.UTC)
PUBLIC_PATHS = ("/", "/privacy", "/terms", "/support")
SITE_PATHS = ("/v1/admin/site", "/v1/admin/site/settings")


class FakeStore:
    def __init__(self) -> None:
        self.settings: Settings | None = None
        self.pages: dict[tuple[str, str], Page] = {}
        self.actors: list[str | None] = []

    def publish(self, body: dict[str, Any]) -> None:
        self.save(parse_site(json.dumps(body).encode()))

    def save(self, parsed: site.Site) -> Settings:
        self.settings = Settings(
            parsed.app_name,
            parsed.support_email,
            parsed.default_language,
            parsed.languages,
            "rev-1",
            UPDATED,
        )
        self.pages = {(p.page, p.lang): p for p in parsed.pages}
        return self.settings


class _NoDb:
    async def commit(self) -> None:
        return None

    async def scalar(self, *_args: Any) -> None:
        # Capabilities read the analytics relay credentials: none are stored.
        return None


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()

    async def load_settings(_session: Any) -> Settings | None:
        return fake.settings

    async def load_page(_session: Any, page: str, lang: str) -> Page | None:
        return fake.pages.get((page, lang))

    async def put(_session: Any, parsed: site.Site, actor: str | None) -> Settings:
        fake.actors.append(actor)
        return fake.save(parsed)

    async def put_settings(_session: Any, name: str, email: str, actor: str | None) -> Any:
        fake.actors.append(actor)
        if fake.settings is None:
            return None
        fake.settings = Settings(
            name,
            email,
            fake.settings.default_language,
            fake.settings.languages,
            "rev-2",
            UPDATED,
        )
        return fake.settings

    # The router calls the functions through the module, so patching the module is enough.
    monkeypatch.setattr(site, "load_settings", load_settings)
    monkeypatch.setattr(site, "load_page", load_page)
    monkeypatch.setattr(site, "put", put)
    monkeypatch.setattr(site, "put_settings", put_settings)
    return fake


@pytest.fixture
def client(store: FakeStore) -> Iterator[TestClient]:
    from app.main import create_app

    async def no_db() -> AsyncIterator[_NoDb]:
        yield _NoDb()

    application = create_app()
    application.dependency_overrides[get_db_session] = no_db
    # No `with`: the lifespan is not started.
    yield TestClient(application, base_url="http://test")


def padded_body(size: int) -> bytes:
    """A valid site body plus an unknown key ``x``, padded to exactly ``size`` bytes."""
    head = json.dumps(site_body()).encode()[:-1] + b',"x":"'
    return head + b"a" * (size - len(head) - 2) + b'"}'


def chunks(body: bytes, size: int = 1024 * 1024) -> Iterator[bytes]:
    # An iterator body is sent chunked, without Content-Length.
    for start in range(0, len(body), size):
        yield body[start : start + size]


def test_site_requires_the_admin_key(client: TestClient, store: FakeStore) -> None:
    calls = (
        ("PUT", "/v1/admin/site", site_body()),
        ("GET", "/v1/admin/site", None),
        ("PUT", "/v1/admin/site/settings", {"app_name": "a", "support_email": "a@b.co"}),
    )
    for method, path, body in calls:
        for headers in ({}, {"X-Admin-Key": "wrong"}, {"X-Admin-Key": ""}):
            response = client.request(method, path, json=body, headers=headers)
            assert response.status_code == 401, (path, headers, response.text)
            assert response.json() == {"detail": "Invalid admin key"}
    assert store.actors == []


def test_capabilities_declare_service_site(client: TestClient) -> None:
    response = client.get("/v1/admin/capabilities", headers=H)
    assert response.status_code == 200, response.text
    features = response.json()["features"]
    assert "service_site" in features
    # Admin API v1.9 legal documents are not implemented on this instance.
    assert "legal_documents" not in features


def test_actor_over_255_code_points_is_400(client: TestClient, store: FakeStore) -> None:
    long_actor = {**H, "X-Admin-Actor": "a" * 256}
    assert client.put("/v1/admin/site", json=site_body(), headers=long_actor).status_code == 400
    settings = client.put(
        "/v1/admin/site/settings",
        json={"app_name": "a", "support_email": "a@b.co"},
        headers=long_actor,
    )
    assert settings.status_code == 400
    assert store.actors == []
    ok = client.put("/v1/admin/site", json=site_body(), headers={**H, "X-Admin-Actor": "a" * 255})
    assert ok.status_code == 200 and store.actors == ["a" * 255]


def test_put_site_rejects_invalid_bodies_with_a_message(client: TestClient) -> None:
    body = site_body()
    find(body, "home")["content"]["cta"]["url"] = "javascript:alert(1)"
    response = client.put("/v1/admin/site", json=body, headers=H)
    assert response.status_code == 422
    assert response.json()["detail"] == (
        "pages[0].content.cta.url: must start with https://apps.apple.com/"
    )
    garbage = client.put("/v1/admin/site", content=b"{", headers=H)
    assert garbage.status_code == 422 and garbage.json()["detail"] == "body: not valid UTF-8 JSON"
    nan = client.put("/v1/admin/site", content=b'{"app_name": NaN}', headers=H)
    assert nan.status_code == 422
    bad_settings = client.put(
        "/v1/admin/site/settings", json={"app_name": "", "support_email": "a@b.co"}, headers=H
    )
    assert bad_settings.status_code == 422
    assert bad_settings.json()["detail"] == "app_name: length must be 1..64 characters"
    extra = client.put(
        "/v1/admin/site/settings",
        json={"app_name": "a", "support_email": "a@b.co", "theme": "x"},
        headers=H,
    )
    assert extra.status_code == 422


def test_put_site_body_over_4_mib_is_413_declared_or_chunked(
    client: TestClient, store: FakeStore
) -> None:
    assert site.BODY_LIMIT == 4 * 1024 * 1024
    over = padded_body(site.BODY_LIMIT + 1)
    assert len(over) == site.BODY_LIMIT + 1
    for path in SITE_PATHS:
        declared = client.put(path, content=over, headers=H)
        assert declared.request.headers["content-length"] == str(len(over))
        assert declared.status_code == 413, (path, declared.text)
        assert isinstance(declared.json()["detail"], str)
        streamed = client.put(path, content=chunks(over), headers=H)
        assert "content-length" not in streamed.request.headers
        assert streamed.request.headers["transfer-encoding"] == "chunked"
        assert streamed.status_code == 413, (path, streamed.text)
    assert store.actors == [] and store.settings is None


def test_put_site_body_of_exactly_4_mib_reaches_validation(
    client: TestClient, store: FakeStore
) -> None:
    exact = padded_body(site.BODY_LIMIT)
    assert len(exact) == site.BODY_LIMIT
    for content in (exact, chunks(exact)):
        response = client.put("/v1/admin/site", content=content, headers=H)
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == "body: unknown keys 'x'"
    assert store.actors == []


SETTINGS_BODY = {"app_name": "a", "support_email": "a@b.co"}


def _with_surrogate_key(body: dict[str, Any]) -> bytes:
    # A lone surrogate as an extra key, next to every required key.
    return json.dumps(body)[:-1].encode() + b', "\\ud800": 1}'


@pytest.mark.parametrize("path", SITE_PATHS)
@pytest.mark.parametrize(
    "payload",
    [b"[" * 100_000, b"1" * 5000, b'{"app_name": ' + b"1" * 5000 + b"}"],
    ids=["deep-nesting", "int-5000-digits", "int-5000-digits-in-object"],
)
def test_hostile_json_is_422_not_500(
    client: TestClient, store: FakeStore, path: str, payload: bytes
) -> None:
    response = client.put(path, content=payload, headers=H)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "body: not valid UTF-8 JSON"
    assert store.actors == []


@pytest.mark.parametrize(
    ("path", "body"),
    [("/v1/admin/site", site_body()), ("/v1/admin/site/settings", SETTINGS_BODY)],
)
def test_lone_surrogate_unknown_key_is_422_and_serialisable(
    client: TestClient, store: FakeStore, path: str, body: dict[str, Any]
) -> None:
    raw = _with_surrogate_key(body)
    assert raw.endswith(b'"\\ud800": 1}')
    response = client.put(path, content=raw, headers=H)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail == "body: unknown keys '\\ud800'"
    detail.encode()
    assert store.actors == []


def test_put_site_response(client: TestClient) -> None:
    response = client.put("/v1/admin/site", json=site_body(("en", "de")), headers=H)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"revision", "updated_at", "pages"}
    assert body["revision"] == "rev-1" and body["updated_at"] == "2026-12-14T10:00:00Z"
    assert [(p["page"], p["lang"], p["public_url"]) for p in body["pages"]] == [
        ("home", "en", "https://test/?lang=en"),
        ("privacy", "en", "https://test/privacy?lang=en"),
        ("terms", "en", "https://test/terms?lang=en"),
        ("support", "en", "https://test/support?lang=en"),
        ("home", "de", "https://test/?lang=de"),
        ("privacy", "de", "https://test/privacy?lang=de"),
        ("terms", "de", "https://test/terms?lang=de"),
        ("support", "de", "https://test/support?lang=de"),
    ]
    assert all(len(p["sha256"]) == 64 for p in body["pages"])


@pytest.mark.parametrize(
    ("host", "base"),
    [
        ("api.example.test", "https://api.example.test"),
        ("chat.example.org:8443", "https://chat.example.org:8443"),
    ],
)
def test_public_url_is_built_from_the_request_host(
    client: TestClient, host: str, base: str
) -> None:
    response = client.put("/v1/admin/site", json=site_body(), headers={**H, "Host": host})
    assert response.status_code == 200, response.text
    assert [p["public_url"] for p in response.json()["pages"]] == [
        f"{base}/?lang=en",
        f"{base}/privacy?lang=en",
        f"{base}/terms?lang=en",
        f"{base}/support?lang=en",
    ]


def test_put_settings_before_and_after_the_site(client: TestClient, store: FakeStore) -> None:
    payload = {"app_name": "Moviraq Pro", "support_email": "help@example.org"}
    early = client.put("/v1/admin/site/settings", json=payload, headers=H)
    assert early.status_code == 409 and isinstance(early.json()["detail"], str)
    store.publish(site_body())
    response = client.put("/v1/admin/site/settings", json=payload, headers=H)
    assert response.status_code == 200
    assert response.json() == {"revision": "rev-2", "updated_at": "2026-12-14T10:00:00Z"}


def test_unpublished_site_is_404(client: TestClient, store: FakeStore) -> None:
    # No admin API v1.9 legal documents on this instance: nothing at all until the first PUT.
    for path in PUBLIC_PATHS:
        assert client.get(path).status_code == 404
        assert client.get(path, params={"lang": "en"}).status_code == 404
        head = client.head(path)
        assert head.status_code == 404 and head.content == b""
    store.publish(site_body())
    for path in PUBLIC_PATHS:
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/html; charset=utf-8"


def test_public_page_headers_and_head(client: TestClient, store: FakeStore) -> None:
    store.publish(site_body(("en", "de"), default="de"))
    for path, page in zip(PUBLIC_PATHS, site.PAGES, strict=True):
        response = client.get(path, params={"v": "rev-1"})
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/html; charset=utf-8"
        assert response.headers["x-site-sha256"] == store.pages[(page, "de")].sha256
        assert response.headers["x-site-revision"] == "rev-1"
        assert response.headers["content-language"] == "de"
        assert response.headers["cache-control"] == "public, max-age=300"
        assert response.headers["content-security-policy"] == CSP
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        head = client.head(path)
        assert head.status_code == 200 and head.content == b""
        assert head.headers["content-length"] == str(len(response.content))
        assert head.headers["x-site-sha256"] == response.headers["x-site-sha256"]
    assert CSP == (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    )


def test_language_selection(client: TestClient, store: FakeStore) -> None:
    store.publish(site_body(("en", "de")))
    english = client.get("/support")
    assert english.headers["content-language"] == "en"
    german = client.get("/support?lang=de&v=x")
    assert german.headers["content-language"] == "de"
    assert german.headers["x-site-sha256"] == store.pages[("support", "de")].sha256
    assert "<h1>Support de</h1>" in german.text
    assert 'href="/support?lang=en" hreflang="en"' in german.text
    for unknown in ("fr", "DE", "", "de-DE", "<x>"):
        response = client.get("/support", params={"lang": unknown})
        assert response.headers["content-language"] == "en"


def test_language_switcher_on_public_pages(client: TestClient, store: FakeStore) -> None:
    store.publish(site_body())
    assert 'class="langs"' not in client.get("/").text
    store.publish(site_body(("en", "ja")))
    for path in PUBLIC_PATHS:
        html = client.get(path, params={"lang": "ja"}).text
        switcher = html.split('<nav class="langs"')[1].split("</nav>")[0]
        assert f'href="{path}?lang=en" hreflang="en"' in switcher
        assert f'href="{path}?lang=ja" hreflang="ja" lang="ja" aria-current="true"' in switcher


def test_site_paths_are_served_only_by_the_site(client: TestClient) -> None:
    # No other route, mount or static file takes /, /privacy, /terms or /support.
    owners: dict[str, set[str]] = {}
    for route in client.app.routes:  # type: ignore[attr-defined]
        path = getattr(route, "path", None)
        if path in PUBLIC_PATHS:
            owners.setdefault(path, set()).add(route.endpoint.__module__)  # type: ignore[attr-defined]
    assert owners == {path: {"app.routers.site"} for path in PUBLIC_PATHS}


def test_site_paths_are_not_in_the_openapi_document(client: TestClient) -> None:
    paths = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    assert not set(PUBLIC_PATHS) & set(paths)
    assert set(SITE_PATHS) <= set(paths)
