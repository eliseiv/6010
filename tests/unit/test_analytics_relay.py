"""Analytics relay (ADR-258 §2) without a database: credential storage is faked, ingest is mocked.

The relay is the router's default; the CRM credentials it reads on every request come from an
in-memory store patched over ``credentials.resolve``. The real storage path (PATCH through the
admin API, undecryptable rows) is covered by ``tests/integration/test_analytics_relay.py``.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from app.core.config import get_settings
from app.db.session import get_db_session
from app.services import analytics_relay as relay
from app.services import credentials

INGEST = "https://ingest.example.test"
TOKEN = "par_" + "R3lay" * 8
PATH = "/tavomu/kepari/sodune"
APP_ID = "3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90"
SEND = {"Content-Type": "application/json", "X-Analytics-App-Id": APP_ID}
EVENTS = b'{"events":[{"name":"app_first_open","installation_id":"i-1"}]}'
MIB = 1024 * 1024
# tests/conftest.py sets ADMIN_API_SECRET before any app module is imported.
ADMIN = {"X-Admin-Key": os.environ["ADMIN_API_SECRET"], "X-Admin-Actor": "crm:test"}

Reply = Callable[[httpx.Request], "httpx.Response | Awaitable[httpx.Response]"]


# --- path and header rules ------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value",
    [
        "/tavomu/kepari/sodune",
        "/v1/analytics/events",
        "/a/b/c",
        "/abc_d-e/0x9/z",
        "/healthy/kepari/sodune",  # only the exact first segment `health` is reserved
        "/v1/adminx/sodune",  # only the `/v1/admin` subtree is reserved
        "/" + "a" * 48,
    ],
)
def test_relay_path_valid_values_are_accepted(value: str) -> None:
    assert credentials.relay_path_error(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "tavomu/kepari/sodune",
        "/Tavomu/kepari/sodune",
        "/tavomu/kepari/sodune/",
        "/tavomu//sodune",
        "/tavomu/{id}/sodune",
        "/tavomu/kepari.json",
        "/-tavomu/kepari",
        "/tavomu/kepari?x=1",
        "/",
        "/" + "a" * 49,
        "/" + "/".join(["abcdefghi"] * 21),  # every segment valid, the path is over 200 chars
    ],
)
def test_relay_path_bad_syntax_is_rejected(value: str) -> None:
    assert credentials.relay_path_error(value) == (
        "Expected an absolute path of lowercase segments: /word/word/word"
    )


@pytest.mark.parametrize(
    "value",
    ["/health", "/healthz/kepari", "/metrics", "/docs/kepari", "/redoc", "/openapi", "/v1/admin/x"],
)
def test_relay_path_reserved_values_are_rejected(value: str) -> None:
    assert credentials.relay_path_error(value) == "Path is reserved by the service"


@pytest.mark.parametrize("value", ["/Tavomu/kepari/sodune", "/docs/kepari/sodune", "relay"])
def test_relay_path_write_is_rejected_without_echo(value: str) -> None:
    spec = credentials._SPEC_BY_ID[credentials.ANALYTICS_RELAY_PATH]
    with pytest.raises(credentials.CredentialValueError) as caught:
        credentials._validate(spec, value)
    assert value not in str(caught.value)


def test_relay_credentials_have_no_env_fallback_and_empty_is_off() -> None:
    for credential_id in (credentials.ANALYTICS_RELAY_TOKEN, credentials.ANALYTICS_RELAY_PATH):
        spec = credentials._SPEC_BY_ID[credential_id]
        assert spec.env_field is None
        assert credentials._env(get_settings(), spec) == ""
        credentials._validate(spec, "")  # "" = off, like every other CRM credential
    token = credentials._SPEC_BY_ID[credentials.ANALYTICS_RELAY_TOKEN]
    credentials._validate(token, "par_" + "Ab9" * 13 + "z")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (APP_ID, APP_ID),
        (APP_ID.upper(), APP_ID),
        (None, None),
        ("", None),
        ("not-a-uuid", None),
        ("{" + APP_ID + "}", None),
        ("urn:uuid:" + APP_ID, None),
        (APP_ID.replace("-", ""), None),
    ],
)
def test_app_id_header_accepts_only_a_canonical_uuid(raw: str | None, expected: str | None) -> None:
    parsed = relay._app_id(raw)
    assert (str(parsed) if parsed is not None else None) == expected


def test_rate_limiter_counts_per_ip_and_resets_each_window(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(relay.time, "monotonic", lambda: now[0])
    limiter = relay._IpRateLimiter()
    assert [limiter.allow("1.1.1.1", 2) for _ in range(3)] == [True, True, False]
    assert limiter.allow("2.2.2.2", 2) is True
    assert limiter.allow(None, 2) is True
    now[0] = relay.RATE_WINDOW_SECONDS + 0.1
    assert limiter.allow("1.1.1.1", 2) is True


def test_rate_limiter_is_bounded_and_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay, "_MAX_TRACKED_IPS", 2)
    limiter = relay._IpRateLimiter()
    assert limiter.allow("1.1.1.1", 1) and limiter.allow("2.2.2.2", 1)
    assert limiter.allow("3.3.3.3", 1) and limiter.allow("3.3.3.3", 1)  # untracked
    assert limiter.allow("1.1.1.1", 1) is False


def _request(peer: str, forwarded: list[str]) -> Any:
    from starlette.requests import Request

    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    return Request({"type": "http", "client": (peer, 1234), "headers": headers})


@pytest.mark.parametrize(
    ("peer", "forwarded", "expected"),
    [
        ("172.18.0.2", ["6.6.6.6, 203.0.113.7"], "203.0.113.7"),  # Traefik appended the last hop
        ("172.18.0.2", ["6.6.6.6", "203.0.113.7"], "203.0.113.7"),
        ("172.18.0.2", [], "172.18.0.2"),
        ("172.18.0.2", ["not-an-ip"], "172.18.0.2"),
        ("203.0.113.9", ["1.2.3.4"], "203.0.113.9"),  # untrusted peer: the header is ignored
    ],
)
def test_client_ip_trusts_forwarded_for_only_from_the_proxy(
    peer: str, forwarded: list[str], expected: str
) -> None:
    assert relay.client_ip(_request(peer, forwarded), get_settings()) == expected


# --- HTTP surface ---------------------------------------------------------------------------------
class Ingest:
    """The product-analytics ingest: records what reached it, answers as scripted."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply: Reply = lambda _request: httpx.Response(200, json={"accepted": 1})

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.reply(request)
        if not isinstance(answer, httpx.Response):
            answer = await answer
        return answer


class Store:
    """CRM credentials as ``credentials.resolve`` returns them; ``broken`` ids are unreadable."""

    def __init__(self) -> None:
        self.values = {
            credentials.ANALYTICS_RELAY_TOKEN: TOKEN,
            credentials.ANALYTICS_RELAY_PATH: PATH,
        }
        self.broken: dict[str, Exception] = {}
        self.reads = 0


class _NoDb:
    async def commit(self) -> None:
        return None


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    fake = Store()

    async def resolve(_session: Any, _settings: Any, credential_id: str) -> str:
        fake.reads += 1
        if credential_id in fake.broken:
            raise fake.broken[credential_id]
        return fake.values.get(credential_id, "")

    @asynccontextmanager
    async def session() -> AsyncIterator[_NoDb]:
        yield _NoDb()

    monkeypatch.setattr(credentials, "resolve", resolve)
    monkeypatch.setattr(relay, "get_session_factory", lambda: session)
    return fake


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    def apply(**values: str) -> None:
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    apply(
        ANALYTICS_INGEST_URL=INGEST,
        ANALYTICS_RELAY_RATE_LIMIT_PER_IP="1200",
        ANALYTICS_RELAY_MAX_INFLIGHT="16",
    )
    return apply


@pytest.fixture
async def ingest(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Ingest]:
    fake = Ingest()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    monkeypatch.setattr(relay, "_client", upstream)
    monkeypatch.setattr(relay, "_limiter", relay._IpRateLimiter())
    monkeypatch.setattr(relay, "_inflight", 0)
    yield fake
    await upstream.aclose()


@pytest.fixture
async def client(
    store: Store, env: Callable[..., None], ingest: Ingest
) -> AsyncIterator[AsyncClient]:
    from app.main import create_app

    async def no_db() -> AsyncIterator[_NoDb]:
        yield _NoDb()

    application = create_app()
    application.dependency_overrides[get_db_session] = no_db
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as ac:
        yield ac


async def assert_plain_404(client: AsyncClient, response: httpx.Response) -> None:
    """The relay's 404 is the framework's own: nothing distinguishes it from an unknown path."""
    reference = await client.post("/NoSuchRoute", content=EVENTS, headers=SEND)
    assert reference.status_code == 404
    assert response.status_code == 404
    assert response.content == reference.content
    assert response.headers["content-type"] == reference.headers["content-type"]
    assert "retry-after" not in response.headers


def switch_off(env: Callable[..., None], store: Store, off: str) -> None:
    if off == "url":
        env(ANALYTICS_INGEST_URL="")
        return
    token, path = credentials.ANALYTICS_RELAY_TOKEN, credentials.ANALYTICS_RELAY_PATH
    store.values[token if off == "token" else path] = ""


# --- switched off: 404 ----------------------------------------------------------------------------
@pytest.mark.parametrize("off", ["url", "token", "path"])
async def test_relay_off_without_url_token_or_path_is_404(
    client: AsyncClient,
    env: Callable[..., None],
    store: Store,
    ingest: Ingest,
    off: str,
) -> None:
    switch_off(env, store, off)
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    await assert_plain_404(client, response)
    features = (await client.get("/v1/admin/capabilities", headers=ADMIN)).json()["features"]
    assert "analytics_relay" not in features
    assert ingest.requests == []


async def test_relay_has_no_fixed_events_route(client: AsyncClient, ingest: Ingest) -> None:
    response = await client.post("/v1/analytics/events", content=EVENTS, headers=SEND)
    await assert_plain_404(client, response)
    assert ingest.requests == []


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH", "HEAD"])
async def test_relay_path_answers_only_post(
    client: AsyncClient, ingest: Ingest, method: str
) -> None:
    response = await client.request(method, PATH, headers=SEND)
    reference = await client.request(method, "/zzz/unknown", headers=SEND)
    assert response.status_code == reference.status_code == 404
    assert response.content == reference.content
    assert ingest.requests == []


async def test_relay_other_post_paths_stay_404(client: AsyncClient, ingest: Ingest) -> None:
    for path in (PATH + "x", "/tavomu/kepari", PATH + "/extra", PATH.upper()):
        response = await client.post(path, content=EVENTS, headers=SEND)
        await assert_plain_404(client, response)
    assert ingest.requests == []


@pytest.mark.parametrize("off", ["url", "token", "path"])
async def test_relay_off_is_indistinguishable_for_any_method_and_body(
    client: AsyncClient, env: Callable[..., None], store: Store, ingest: Ingest, off: str
) -> None:
    switch_off(env, store, off)
    big = b" " * (2 * MIB)
    for method in ("POST", "GET", "PUT"):
        for body in (b"", big):
            response = await client.request(method, PATH, content=body, headers=SEND)
            reference = await client.request(method, "/zzz/unknown", content=body, headers=SEND)
            assert response.status_code == reference.status_code == 404, (method, len(body))
            assert response.content == reference.content
            assert dict(response.headers) == dict(reference.headers)
    assert ingest.requests == []


async def test_routed_paths_keep_their_answers(client: AsyncClient, ingest: Ingest) -> None:
    # A GET-only route answered with POST is still 405, the relay never sees it.
    assert (await client.post("/privacy", content=EVENTS, headers=SEND)).status_code == 405
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    assert ingest.requests == []


async def test_unknown_paths_do_not_reach_the_credentials(
    client: AsyncClient, store: Store
) -> None:
    for path in ("/Upper/Case", "/docs/x", "/zzz/"):
        assert (await client.post(path, content=EVENTS, headers=SEND)).status_code == 404
    assert (await client.get("/zzz/unknown")).status_code == 404
    assert store.reads == 0


# --- configuration failures -----------------------------------------------------------------------
async def test_relay_failure_reading_path_is_404_and_logged_once_a_minute(
    client: AsyncClient,
    store: Store,
    ingest: Ingest,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store.broken[credentials.ANALYTICS_RELAY_PATH] = OperationalError(
        "SELECT 1", {}, OSError("connection refused")
    )
    monkeypatch.setattr(relay, "_config_logged_at", float("-inf"))

    def records() -> list[logging.LogRecord]:
        return [
            r
            for r in caplog.records
            if r.getMessage().startswith("analytics_relay_config_unavailable")
        ]

    with caplog.at_level(logging.DEBUG, logger=relay.logger.name):
        for _ in range(3):
            response = await client.post(PATH, content=EVENTS, headers=SEND)
            await assert_plain_404(client, response)
        [record] = records()
        assert record.levelno == logging.ERROR
        assert "credential_id=analytics.relay_path" in record.getMessage()
        assert "error_type=OperationalError" in record.getMessage()

        monkeypatch.setattr(relay, "_config_logged_at", time.monotonic() - 61)
        assert (await client.post(PATH, content=EVENTS, headers=SEND)).status_code == 404
        assert len(records()) == 2
    assert ingest.requests == []


@pytest.mark.parametrize(
    "error", [OSError("connection refused"), credentials.CredentialUnavailableError("rotated")]
)
async def test_relay_unreadable_path_is_404(
    client: AsyncClient, store: Store, ingest: Ingest, error: Exception
) -> None:
    store.broken[credentials.ANALYTICS_RELAY_PATH] = error
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    await assert_plain_404(client, response)
    features = (await client.get("/v1/admin/capabilities", headers=ADMIN)).json()["features"]
    assert "analytics_relay" not in features
    assert ingest.requests == []


async def test_relay_unreadable_token_on_matched_path_is_503(
    client: AsyncClient, store: Store, ingest: Ingest
) -> None:
    store.broken[credentials.ANALYTICS_RELAY_TOKEN] = credentials.CredentialUnavailableError("x")
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"
    assert ingest.requests == []


async def test_relay_path_change_applies_to_the_next_request(
    client: AsyncClient, store: Store, ingest: Ingest
) -> None:
    assert (await client.post(PATH, content=EVENTS, headers=SEND)).status_code == 200
    new_path = "/morivu/tesako/lunebi"
    store.values[credentials.ANALYTICS_RELAY_PATH] = new_path
    await assert_plain_404(client, await client.post(PATH, content=EVENTS, headers=SEND))
    assert (await client.post(new_path, content=EVENTS, headers=SEND)).status_code == 200
    assert len(ingest.requests) == 2


async def test_stored_path_of_bad_shape_is_never_served(
    client: AsyncClient, store: Store, ingest: Ingest
) -> None:
    store.values[credentials.ANALYTICS_RELAY_PATH] = "/v1/admin/x"
    await assert_plain_404(client, await client.post("/v1/admin/x", content=EVENTS, headers=SEND))
    assert ingest.requests == []


# --- capabilities ---------------------------------------------------------------------------------
async def test_capabilities_advertise_the_enabled_relay(client: AsyncClient) -> None:
    response = await client.get("/v1/admin/capabilities", headers=ADMIN)
    assert response.status_code == 200, response.text
    assert "analytics_relay" in response.json()["features"]


@pytest.mark.parametrize("path", ["/privacy", "/api/transcriptions", "/terms"])
async def test_capabilities_omit_a_shadowed_relay_path(
    client: AsyncClient, store: Store, path: str
) -> None:
    store.values[credentials.ANALYTICS_RELAY_PATH] = path
    features = (await client.get("/v1/admin/capabilities", headers=ADMIN)).json()["features"]
    assert "analytics_relay" not in features


# --- client checks before the ingest --------------------------------------------------------------
@pytest.mark.parametrize("app_id", [None, "", "not-a-uuid", "{" + APP_ID + "}"])
async def test_relay_without_canonical_app_id_is_400(
    client: AsyncClient, ingest: Ingest, app_id: str | None
) -> None:
    headers = {"Content-Type": "application/json"}
    if app_id is not None:
        headers["X-Analytics-App-Id"] = app_id
    response = await client.post(PATH, content=EVENTS, headers=headers)
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_body"}
    assert ingest.requests == []


async def test_relay_rate_limit_is_per_ip_and_answers_429(
    client: AsyncClient, env: Callable[..., None], ingest: Ingest
) -> None:
    env(ANALYTICS_RELAY_RATE_LIMIT_PER_IP="2")
    first = {**SEND, "X-Forwarded-For": "203.0.113.1"}  # ASGITransport peer 127.0.0.1 is trusted
    for _ in range(2):
        assert (await client.post(PATH, content=EVENTS, headers=first)).status_code == 200
    limited = await client.post(PATH, content=EVENTS, headers=first)
    assert limited.status_code == 429
    assert limited.json() == {"error": "rate_limited"}
    assert limited.headers["retry-after"] == "60"
    other = {**SEND, "X-Forwarded-For": "203.0.113.2"}
    assert (await client.post(PATH, content=EVENTS, headers=other)).status_code == 200
    assert len(ingest.requests) == 3


async def test_relay_declared_body_over_1_mib_is_413(client: AsyncClient, ingest: Ingest) -> None:
    response = await client.post(PATH, content=b" " * (MIB + 1), headers=SEND)
    assert response.status_code == 413
    assert response.json() == {"error": "payload_too_large"}
    assert ingest.requests == []


async def test_relay_streamed_body_over_1_mib_is_413(client: AsyncClient, ingest: Ingest) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b" " * (512 * 1024)

    response = await client.post(PATH, content=chunks(), headers=SEND)
    assert response.status_code == 413
    assert response.json() == {"error": "payload_too_large"}
    assert ingest.requests == []


async def test_relay_body_of_exactly_1_mib_is_forwarded(
    client: AsyncClient, ingest: Ingest
) -> None:
    body = b" " * MIB
    response = await client.post(PATH, content=body, headers=SEND)
    assert response.status_code == 200, response.text
    assert ingest.requests[0].content == body


async def test_relay_busy_when_inflight_is_exhausted(
    client: AsyncClient, env: Callable[..., None], ingest: Ingest
) -> None:
    env(ANALYTICS_RELAY_MAX_INFLIGHT="1")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def held(_request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"accepted": 1})

    ingest.reply = held
    first = asyncio.create_task(client.post(PATH, content=EVENTS, headers=SEND))
    try:
        async with asyncio.timeout(10):
            await entered.wait()
        busy = await client.post(PATH, content=EVENTS, headers=SEND)
    finally:
        release.set()
    assert (await first).status_code == 200
    assert busy.status_code == 503
    assert busy.json() == {"error": "relay_busy"}
    assert busy.headers["retry-after"] == "5"
    assert len(ingest.requests) == 1

    ingest.reply = lambda _request: httpx.Response(200, json={"accepted": 1})
    assert (await client.post(PATH, content=EVENTS, headers=SEND)).status_code == 200


async def test_relay_busy_on_upstream_pool_timeout(client: AsyncClient, ingest: Ingest) -> None:
    def pool_exhausted(request: httpx.Request) -> httpx.Response:
        raise httpx.PoolTimeout("no free connection", request=request)

    ingest.reply = pool_exhausted
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    assert response.status_code == 503
    assert response.json() == {"error": "relay_busy"}
    assert response.headers["retry-after"] == "5"


# --- the request to the ingest --------------------------------------------------------------------
async def test_relay_forwards_body_bytes_and_encoding_unchanged(
    client: AsyncClient, ingest: Ingest
) -> None:
    body = gzip.compress(EVENTS)
    response = await client.post(
        PATH,
        content=body,
        headers={
            **SEND,
            "X-Analytics-App-Id": APP_ID.upper(),
            "Content-Encoding": "gzip",
            "Authorization": "Bearer client-token",
            "X-API-Key": "client-api-key",
            "X-Analytics-Installation": "i-1",
            "Cookie": "session=1",
        },
    )
    assert response.status_code == 200, response.text

    [sent] = ingest.requests
    assert sent.method == "POST"
    assert str(sent.url) == f"{INGEST}/v1/events"
    assert sent.content == body  # still gzip: the relay does not decode
    assert sent.headers["content-encoding"] == "gzip"
    assert sent.headers["content-type"] == "application/json"
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert sent.headers["x-analytics-app-id"] == APP_ID
    for header in ("x-analytics-installation", "cookie", "x-api-key"):
        assert header not in sent.headers
    assert not any("client-token" in value for value in sent.headers.values())


async def test_relay_without_content_encoding_sends_none(
    client: AsyncClient, ingest: Ingest
) -> None:
    assert (await client.post(PATH, content=EVENTS, headers=SEND)).status_code == 200
    [sent] = ingest.requests
    assert sent.content == EVENTS
    assert "content-encoding" not in sent.headers


def test_upstream_client_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay, "_client", None)
    upstream = relay._get_client(get_settings())
    try:
        assert upstream.follow_redirects is False
        assert upstream.timeout == httpx.Timeout(connect=3.0, read=40.0, write=5.0, pool=1.0)
        assert upstream._trust_env is False
    finally:
        asyncio.run(relay.close_client())


# --- the answer to the client ---------------------------------------------------------------------
@pytest.mark.parametrize("status", [200, 400, 401, 403, 413, 429, 503])
async def test_relay_passes_through_ingest_json_object_answers(
    client: AsyncClient, ingest: Ingest, status: int
) -> None:
    body = b'{"accepted": 2,  "rejected": [{"index": 0, "reason": "app_mismatch"}]}'
    ingest.reply = lambda _request: httpx.Response(
        status,
        content=body,
        headers={"Content-Type": "application/json; charset=utf-8", "Retry-After": "17"},
    )
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    assert response.status_code == status
    assert response.content == body
    assert response.headers["content-type"] == "application/json"
    assert response.headers["retry-after"] == "17"


async def test_relay_passes_through_without_retry_after_when_ingest_sent_none(
    client: AsyncClient, ingest: Ingest
) -> None:
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    assert response.status_code == 200
    assert response.json() == {"accepted": 1}
    assert "retry-after" not in response.headers


@pytest.mark.parametrize(
    ("status", "content"),
    [
        (200, b"<html>ok</html>"),
        (502, b"<html><body>502 Bad Gateway</body></html>"),
        (200, b"[1, 2]"),
        (200, b'"accepted"'),
        (200, b""),
        (500, b'{"error": "internal"}'),
        (404, b'{"detail": "Not Found"}'),
        (302, b"{}"),
    ],
)
async def test_relay_other_ingest_answers_are_503_unavailable(
    client: AsyncClient,
    ingest: Ingest,
    caplog: pytest.LogCaptureFixture,
    status: int,
    content: bytes,
) -> None:
    ingest.reply = lambda _request: httpx.Response(
        status, content=content, headers={"Retry-After": "17"}
    )
    headers = {**SEND, "X-Forwarded-For": "203.0.113.5"}
    with caplog.at_level(logging.DEBUG, logger=relay.logger.name):
        response = await client.post(PATH, content=EVENTS, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"
    [record] = [
        r for r in caplog.records if r.getMessage().startswith("analytics_relay_upstream_failed")
    ]
    assert record.levelno == logging.WARNING
    message = record.getMessage()
    assert f"upstream_status={status}" in message and "error_type=unexpected_response" in message
    for secret in (APP_ID, "203.0.113.5", "app_first_open", TOKEN):
        assert secret not in message


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("connect timeout"),
        httpx.ReadTimeout("read timeout"),
        httpx.ReadError("connection reset by peer"),
        httpx.RemoteProtocolError("server disconnected without sending a response"),
    ],
)
async def test_relay_transport_failures_are_503_unavailable(
    client: AsyncClient, ingest: Ingest, error: httpx.HTTPError
) -> None:
    def fail(_request: httpx.Request) -> httpx.Response:
        raise error

    ingest.reply = fail
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"


async def test_relay_overall_deadline_is_503_unavailable(
    client: AsyncClient, ingest: Ingest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(relay, "DEADLINE_SECONDS", 0.05)
    never = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        await never.wait()
        return httpx.Response(200, json={})

    ingest.reply = hang
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"
