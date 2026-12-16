"""Analytics relay (ADR-258 §2) against real PostgreSQL: the CRM credentials are written through
``/v1/admin/credentials`` and read by the relay on every request; the ingest is an
``httpx.MockTransport``. Behaviour that does not depend on storage is in the unit suite.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.services import analytics_relay as relay
from app.services import credentials

pytestmark = pytest.mark.asyncio

INGEST = "https://ingest.example.test"
TOKEN = "par_" + "R3lay" * 8
PATH = "/tavomu/kepari/sodune"
APP_ID = "3f0c2a8e-5b7d-4c1e-9a6f-2d8b7e4c1a90"
SEND = {"Content-Type": "application/json", "X-Analytics-App-Id": APP_ID}
EVENTS = b'{"events":[{"name":"app_first_open","installation_id":"i-1"}]}'
CREDENTIALS = "/v1/admin/credentials"


class Ingest:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"accepted": 1})


@pytest.fixture
async def ingest(monkeypatch: pytest.MonkeyPatch, session_factory) -> AsyncIterator[Ingest]:
    monkeypatch.setenv("ANALYTICS_INGEST_URL", INGEST)
    get_settings.cache_clear()
    fake = Ingest()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    monkeypatch.setattr(relay, "_client", upstream)
    monkeypatch.setattr(relay, "_limiter", relay._IpRateLimiter())
    # The relay opens its own session (it is not a FastAPI dependency).
    monkeypatch.setattr(relay, "get_session_factory", lambda: session_factory)
    yield fake
    await upstream.aclose()


async def write(client: AsyncClient, admin_headers, credential_id: str, value: str | None):
    return await client.patch(
        f"{CREDENTIALS}/{credential_id}", json={"value": value}, headers=admin_headers
    )


async def enable(client: AsyncClient, admin_headers) -> None:
    for credential_id, value in (
        (credentials.ANALYTICS_RELAY_TOKEN, TOKEN),
        (credentials.ANALYTICS_RELAY_PATH, PATH),
    ):
        response = await write(client, admin_headers, credential_id, value)
        assert response.status_code == 200, response.text
        assert value not in response.text
        assert response.json()["effective_after_seconds"] == 0


async def features(client: AsyncClient, admin_headers) -> list[str]:
    response = await client.get("/v1/admin/capabilities", headers=admin_headers)
    assert response.status_code == 200, response.text
    return list(response.json()["features"])


async def store_raw(session: AsyncSession, credential_id: str, value: str) -> None:
    """A value encrypted with a key this instance does not hold: the stored value is unreadable."""
    foreign = Fernet(Fernet.generate_key()).encrypt(value.encode()).decode()
    await session.execute(
        text(
            "INSERT INTO crm_credentials (credential_id, value_enc, fingerprint) "
            "VALUES (:id, :v, 'x')"
        ),
        {"id": credential_id, "v": foreign},
    )
    await session.commit()


async def assert_plain_404(client: AsyncClient, response: httpx.Response) -> None:
    reference = await client.post("/NoSuchRoute", content=EVENTS, headers=SEND)
    assert response.status_code == reference.status_code == 404
    assert response.content == reference.content
    assert response.headers["content-type"] == reference.headers["content-type"]


async def test_relay_credentials_are_listed_unset_by_default(client, admin_headers, ingest) -> None:
    response = await client.get(CREDENTIALS, headers=admin_headers)
    items = {item["credential_id"]: item for item in response.json()["items"]}
    for credential_id in (credentials.ANALYTICS_RELAY_TOKEN, credentials.ANALYTICS_RELAY_PATH):
        assert items[credential_id]["source"] == "unset"
        assert items[credential_id]["configured"] is False
    assert "analytics_relay" not in await features(client, admin_headers)
    await assert_plain_404(client, await client.post(PATH, content=EVENTS, headers=SEND))
    assert ingest.requests == []


async def test_relay_written_by_crm_forwards_and_is_advertised(
    client, admin_headers, ingest
) -> None:
    await enable(client, admin_headers)
    assert "analytics_relay" in await features(client, admin_headers)
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    assert response.status_code == 200, response.text
    [sent] = ingest.requests
    assert sent.content == EVENTS
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("credential_id", [credentials.ANALYTICS_RELAY_TOKEN, "path"])
@pytest.mark.parametrize("value", ["", None])
async def test_relay_switched_off_in_crm_is_404(
    client, admin_headers, ingest, credential_id: str, value: str | None
) -> None:
    await enable(client, admin_headers)
    target = credentials.ANALYTICS_RELAY_PATH if credential_id == "path" else credential_id
    assert (await write(client, admin_headers, target, value)).status_code == 200
    await assert_plain_404(client, await client.post(PATH, content=EVENTS, headers=SEND))
    assert "analytics_relay" not in await features(client, admin_headers)
    assert ingest.requests == []


async def test_relay_path_change_in_crm_applies_to_the_next_request(
    client, admin_headers, ingest
) -> None:
    await enable(client, admin_headers)
    assert (await client.post(PATH, content=EVENTS, headers=SEND)).status_code == 200
    new_path = "/morivu/tesako/lunebi"
    written = await write(client, admin_headers, credentials.ANALYTICS_RELAY_PATH, new_path)
    assert written.status_code == 200, written.text

    await assert_plain_404(client, await client.post(PATH, content=EVENTS, headers=SEND))
    assert (await client.post(new_path, content=EVENTS, headers=SEND)).status_code == 200
    assert len(ingest.requests) == 2


@pytest.mark.parametrize(
    "value",
    [
        "/Morivu/tesako/lunebi",
        "morivu/tesako/lunebi",
        "/morivu/tesako/lunebi/",
        "/morivu/{id}/lunebi",
        "/docs/tesako/lunebi",
        "/health",
        "/openapi/tesako",
        "/v1/admin/tesako",
    ],
)
async def test_relay_path_bad_value_is_400_without_echo(
    client, admin_headers, ingest, value: str
) -> None:
    await enable(client, admin_headers)
    response = await write(client, admin_headers, credentials.ANALYTICS_RELAY_PATH, value)
    assert response.status_code == 400
    assert isinstance(response.json()["detail"], str)
    assert value not in response.text
    # Nothing was written: the relay still serves the stored path.
    assert (await client.post(PATH, content=EVENTS, headers=SEND)).status_code == 200


async def test_relay_undecryptable_path_is_404(
    client, admin_headers, ingest, db_session: AsyncSession
) -> None:
    assert (await write(client, admin_headers, credentials.ANALYTICS_RELAY_TOKEN, TOKEN)).is_success
    await store_raw(db_session, credentials.ANALYTICS_RELAY_PATH, PATH)
    await assert_plain_404(client, await client.post(PATH, content=EVENTS, headers=SEND))
    assert "analytics_relay" not in await features(client, admin_headers)
    assert ingest.requests == []


async def test_relay_undecryptable_token_on_matched_path_is_503(
    client, admin_headers, ingest, db_session: AsyncSession
) -> None:
    assert (await write(client, admin_headers, credentials.ANALYTICS_RELAY_PATH, PATH)).is_success
    await store_raw(db_session, credentials.ANALYTICS_RELAY_TOKEN, TOKEN)
    response = await client.post(PATH, content=EVENTS, headers=SEND)
    assert response.status_code == 503
    assert response.json() == {"error": "relay_unavailable"}
    assert response.headers["retry-after"] == "30"
    assert ingest.requests == []


async def test_relay_writes_nothing_to_the_database(
    client, admin_headers, ingest, db_session: AsyncSession
) -> None:
    await enable(client, admin_headers)
    before = (await db_session.execute(text("SELECT count(*) FROM crm_credentials"))).scalar()
    assert (await client.post(PATH, content=EVENTS, headers=SEND)).status_code == 200
    after = (await db_session.execute(text("SELECT count(*) FROM crm_credentials"))).scalar()
    usage = (await db_session.execute(text("SELECT count(*) FROM provider_usage"))).scalar()
    assert before == after == 2 and usage == 0
