"""Relay of client product-analytics events to the product-analytics ingest (ADR-258 §2).

The path is the CRM credential ``analytics.relay_path`` (unique per backend), so there is no route
for it: the relay is the router's ``default``, reached only by a request no route matched, and it
serves ``POST`` on exactly the effective path. Any other request, and the relay path while the
relay is off, gets the framework's own ``404``. The path and the key are read on every request, so
a CRM write takes effect without a restart.

No API key, no database writes, no retries: the client body reaches the ingest byte for byte.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
import uuid
from collections.abc import Sequence
from functools import lru_cache

import httpx
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.session import get_session_factory
from app.services import credentials

logger = get_logger(__name__)

APP_ID_HEADER = "X-Analytics-App-Id"
BODY_LIMIT = 1024 * 1024
# Longer than the ingest nginx `proxy_read_timeout 30s`: a slow ingest ends with its own 504.
DEADLINE_SECONDS = 45.0
_TIMEOUT = httpx.Timeout(connect=3.0, read=40.0, write=5.0, pool=1.0)
_PASSED_THROUGH = frozenset({200, 400, 401, 403, 413, 429, 503})
_FORWARDED_HEADERS = ("content-type", "content-encoding")
RATE_WINDOW_SECONDS = 60
_BUSY_RETRY_AFTER_SECONDS = 5
_UNAVAILABLE_RETRY_AFTER_SECONDS = 30
# Distinct client IPs counted per window; past it new IPs pass uncounted (fail-open, bounded RAM).
_MAX_TRACKED_IPS = 100_000
_CONFIG_LOG_INTERVAL_SECONDS = 60.0

_client: httpx.AsyncClient | None = None
_inflight = 0
_config_logged_at = -_CONFIG_LOG_INTERVAL_SECONDS


class _IpRateLimiter:
    """Fixed one-minute window per client IP, in this process (the service has no Redis)."""

    def __init__(self) -> None:
        self._window = -1
        self._counts: dict[str, int] = {}

    def allow(self, ip: str | None, limit: int) -> bool:
        if ip is None:
            return True
        window = int(time.monotonic() // RATE_WINDOW_SECONDS)
        if window != self._window:
            self._window = window
            self._counts.clear()
        count = self._counts.get(ip, 0)
        if count == 0 and len(self._counts) >= _MAX_TRACKED_IPS:
            return True
        self._counts[ip] = count + 1
        return count < limit


_limiter = _IpRateLimiter()


@lru_cache(maxsize=4)
def _trusted_proxies(raw: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks = []
    for item in raw.split(","):
        try:
            networks.append(ipaddress.ip_network(item.strip(), strict=False))
        except ValueError:
            continue
    return tuple(networks)


def client_ip(request: Request, settings: Settings) -> str | None:
    """The client IP: the last ``X-Forwarded-For`` hop when the peer is the trusted proxy.

    The last hop is the one the proxy itself appended, so a client cannot choose it.
    """
    peer = request.client.host if request.client is not None else None
    if peer is None:
        return None
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not any(address in net for net in _trusted_proxies(settings.TRUSTED_PROXY_CIDRS)):
        return peer
    hops = [
        hop.strip()
        for header in request.headers.getlist("x-forwarded-for")
        for hop in header.split(",")
        if hop.strip()
    ]
    if not hops:
        return peer
    try:
        return str(ipaddress.ip_address(hops[-1]))
    except ValueError:
        return peer


def _enabled(ingest_url: str, token: str, path: str) -> bool:
    return bool(ingest_url and token and path) and credentials.relay_path_error(path) is None


def _shadowed(routes: Sequence[BaseRoute], path: str) -> bool:
    """A route (or its slash-redirect) takes ``path`` before the relay, the router's default."""
    for candidate in (path, path + "/"):
        scope: Scope = {"type": "http", "method": "POST", "path": candidate, "root_path": ""}
        if any(route.matches(scope)[0] is not Match.NONE for route in routes):
            return True
    return False


async def advertised(
    session: AsyncSession, settings: Settings, routes: Sequence[BaseRoute]
) -> bool:
    """The ``analytics_relay`` capability: the relay is on and reachable."""
    try:
        token = await credentials.resolve(session, settings, credentials.ANALYTICS_RELAY_TOKEN)
        path = await credentials.resolve(session, settings, credentials.ANALYTICS_RELAY_PATH)
    except (SQLAlchemyError, OSError, credentials.CredentialUnavailableError):
        return False
    return _enabled(settings.ANALYTICS_INGEST_URL, token, path) and not _shadowed(routes, path)


def _get_client(settings: Settings) -> httpx.AsyncClient:
    global _client
    if _client is None:
        size = settings.ANALYTICS_RELAY_MAX_INFLIGHT
        _client = httpx.AsyncClient(
            timeout=_TIMEOUT,
            limits=httpx.Limits(max_connections=size, max_keepalive_connections=size),
            verify=True,
            follow_redirects=False,
            trust_env=False,
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None


def _error(status: int, code: str, retry_after: int | None = None) -> Response:
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return JSONResponse({"error": code}, status_code=status, headers=headers)


def _unavailable(error_type: str, upstream_status: int | None) -> Response:
    # Neither the body, the client IP nor the X-Analytics-* headers go to the log.
    logger.warning(
        "analytics_relay_upstream_failed error_type=%s upstream_status=%s",
        error_type,
        upstream_status,
    )
    return _error(503, "relay_unavailable", _UNAVAILABLE_RETRY_AFTER_SECONDS)


def _app_id(raw: str | None) -> uuid.UUID | None:
    if raw is None:
        return None
    try:
        parsed = uuid.UUID(raw)
    except ValueError:
        return None
    return parsed if str(parsed) == raw.lower() else None


def _declared_too_large(request: Request) -> bool:
    try:
        return int(request.headers.get("content-length", "0")) > BODY_LIMIT
    except ValueError:
        return False  # the stream check still bounds the body


async def _read_body(request: Request) -> bytes | None:
    """The body, or ``None`` once it exceeds ``BODY_LIMIT``."""
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > BODY_LIMIT:
            return None
    return bytes(body)


def _json_object(content: bytes) -> bool:
    try:
        return isinstance(json.loads(content), dict)
    except ValueError:
        return False


async def _forward(
    request: Request, body: bytes, app_id: uuid.UUID, settings: Settings, token: str
) -> Response:
    headers = {"Authorization": f"Bearer {token}", APP_ID_HEADER: str(app_id)}
    for name in _FORWARDED_HEADERS:
        value = request.headers.get(name)
        if value:
            headers[name] = value
    url = f"{settings.ANALYTICS_INGEST_URL.rstrip('/')}/v1/events"
    try:
        async with asyncio.timeout(DEADLINE_SECONDS):
            upstream = await _get_client(settings).post(url, content=body, headers=headers)
    except httpx.PoolTimeout:
        return _error(503, "relay_busy", _BUSY_RETRY_AFTER_SECONDS)
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
        return _unavailable(type(exc).__name__, None)
    if upstream.status_code not in _PASSED_THROUGH or not _json_object(upstream.content):
        return _unavailable("unexpected_response", upstream.status_code)
    retry_after = upstream.headers.get("retry-after")
    return Response(
        upstream.content,
        status_code=upstream.status_code,
        media_type="application/json",
        headers={"Retry-After": retry_after} if retry_after else None,
    )


async def _relay(request: Request, settings: Settings, token: str) -> Response:
    global _inflight
    app_id = _app_id(request.headers.get(APP_ID_HEADER))
    if app_id is None:
        return _error(400, "invalid_body")
    if not _limiter.allow(client_ip(request, settings), settings.ANALYTICS_RELAY_RATE_LIMIT_PER_IP):
        return _error(429, "rate_limited", RATE_WINDOW_SECONDS)
    if _declared_too_large(request):
        return _error(413, "payload_too_large")
    try:
        body = await _read_body(request)
    except ClientDisconnect:
        return _error(400, "invalid_body")
    if body is None:
        return _error(413, "payload_too_large")
    # Non-waiting semaphore: the check and the increment run without an await in between.
    if _inflight >= settings.ANALYTICS_RELAY_MAX_INFLIGHT:
        return _error(503, "relay_busy", _BUSY_RETRY_AFTER_SECONDS)
    _inflight += 1
    try:
        return await _forward(request, body, app_id, settings, token)
    finally:
        _inflight -= 1


async def _resolve(settings: Settings, credential_id: str) -> str | None:
    """The effective value, or ``None`` when the database or the stored value is unreadable."""
    global _config_logged_at
    try:
        async with get_session_factory()() as session:
            return await credentials.resolve(session, settings, credential_id)
    except (SQLAlchemyError, OSError, credentials.CredentialUnavailableError) as exc:
        # Every unmatched POST of a relay-like shape gets here during an outage: log once a minute.
        now = time.monotonic()
        if now - _config_logged_at >= _CONFIG_LOG_INTERVAL_SECONDS:
            _config_logged_at = now
            logger.error(
                "analytics_relay_config_unavailable credential_id=%s error_type=%s",
                credential_id,
                type(exc).__name__,
            )
        return None


def handler(not_found: ASGIApp) -> ASGIApp:
    """The router's ``default``: the relay on its effective path, ``not_found`` elsewhere."""

    async def relay(scope: Scope, receive: Receive, send: Send) -> None:
        settings = get_settings()
        path = scope["path"] if scope["type"] == "http" else ""
        # Cheap filters first: an unmatched request costs no query unless it could be the relay.
        if (
            scope.get("method") != "POST"
            or not settings.ANALYTICS_INGEST_URL
            or credentials.relay_path_error(path)
        ):
            await not_found(scope, receive, send)
            return
        # Until the path is known to be the relay's, a failure must look like any unknown path.
        relay_path = await _resolve(settings, credentials.ANALYTICS_RELAY_PATH)
        if relay_path is None or relay_path != path:
            await not_found(scope, receive, send)
            return
        token = await _resolve(settings, credentials.ANALYTICS_RELAY_TOKEN)
        if token is None:
            response = _error(503, "relay_unavailable", _UNAVAILABLE_RETRY_AFTER_SECONDS)
        elif not _enabled(settings.ANALYTICS_INGEST_URL, token, relay_path):
            await not_found(scope, receive, send)
            return
        else:
            response = await _relay(Request(scope, receive), settings, token)
        await response(scope, receive, send)

    return relay
