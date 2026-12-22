"""Streamable HTTP application (``/mcp``) with bearer-token auth and background indexing.

Run with ``python -m chatlog_mcp http`` or ``uvicorn chatlog_mcp.app:app --port 5001``
(``app`` is created on first access, so importing this module reads no settings).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import anyio
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from chatlog_core import __version__
from chatlog_core.access import SCOPE_READ
from chatlog_core.runtime import Core
from chatlog_core.service import ChatlogService
from chatlog_core.settings import Settings, SettingsError
from chatlog_mcp.auth import (
    CompositeTokenVerifier,
    JwtTokenVerifier,
    PmKeyVerifier,
    SigningKeySource,
    client_addr_source,
    set_client_addr,
    token_principal,
)
from chatlog_mcp.server import build_server

log = logging.getLogger("chatlog_mcp")

MCP_PATH = "/mcp"
AUDIT_PURGE_SECONDS = 24 * 3600


def allowed_hosts(settings: Settings) -> list[str]:
    """Host header values accepted (DNS rebinding protection); a bare host also matches any port."""
    hosts = {"127.0.0.1", "localhost", "[::1]", *settings.allowed_hosts}
    if settings.public_url:
        hosts.add(urlsplit(settings.public_url).netloc)
    if settings.http_host not in ("0.0.0.0", "::", ""):
        hosts.add(settings.http_host)
    out: set[str] = set()
    for host in hosts:
        out.add(host)
        if ":" not in host.rpartition("]")[2]:  # no port given
            out.add(f"{host}:*")
    return sorted(out)


def allowed_origins(settings: Settings) -> list[str]:
    """Browser origins accepted; non-browser clients (Claude Code, Codex) send no Origin header."""
    origins = {"http://127.0.0.1:*", "http://localhost:*", "https://claude.ai", "https://claude.com"}
    if settings.public_url:
        parts = urlsplit(settings.public_url)
        origins.add(f"{parts.scheme}://{parts.netloc}")
    return sorted(origins)


async def index_loop(core: Core, interval: float) -> None:
    """Keep the index current while the server runs; prune the audit log daily."""
    last_purge = 0.0
    while True:
        try:
            stats = await anyio.to_thread.run_sync(core.indexer.update)
            if stats.threads_changed or stats.threads_removed or stats.notes:
                log.info(
                    "index: %d chats changed, +%d ~%d -%d messages in %.2fs; %s",
                    stats.threads_changed, stats.messages_added, stats.messages_updated,
                    stats.messages_removed, stats.seconds, "; ".join(stats.notes) or "no notes",
                )
            now = anyio.current_time()
            if now - last_purge >= AUDIT_PURGE_SECONDS:
                removed = await anyio.to_thread.run_sync(
                    lambda: core.state.purge_audit(older_than_days=core.settings.audit_retention_days)
                )
                last_purge = now
                if removed:
                    log.info("audit: removed %d entries older than %d days", removed, core.settings.audit_retention_days)
        except Exception:
            log.exception("background indexing failed; retrying in %.0fs", interval)
        await anyio.sleep(interval)


async def projects_loop(core: Core, interval: float) -> None:
    """Mirror pm-assist's project registry: once at startup, then every interval.

    A failing sync keeps the previous data (the sync itself logs); failures
    here are only logged as well, so one bad reply never stops the loop.
    """
    while True:
        if core.projects is not None:
            try:
                result = await anyio.to_thread.run_sync(core.projects.sync)
                if result.error:
                    log.warning("projects sync failed: %s; retrying in %.0fs", result.error, interval)
                else:
                    log.info("projects: %d chats sent, %d registered, %d open via projects in %.2fs",
                             result.threads_sent, result.registered, result.opened, result.seconds)
            except Exception:
                log.exception("projects sync failed unexpectedly; retrying in %.0fs", interval)
        await anyio.sleep(interval)


def auth_stack(settings: Settings, *, jwks_client: SigningKeySource | None = None) -> tuple[TokenVerifier, AuthSettings]:
    """The token verifier and auth settings for the HTTP server, from ``settings``.

    ``pk_`` personal keys from pm-assist are checked against the business service's
    key-check endpoint (``PmKeyVerifier``; needs both ``CHATLOG_KEY_CHECK_URL`` and
    ``CHATLOG_KEY_CHECK_SECRET``, which ``Settings.from_env`` requires together).
    With ``oauth_issuer`` set, OAuth access tokens from that authorization server are
    accepted next to them, and the SDK publishes RFC 9728 protected-resource
    metadata at ``/.well-known/oauth-protected-resource/mcp`` (derived from
    ``resource_server_url``) and points 401s at it. ``validate_token_resource`` stays
    off: the JWT verifier checks ``aud`` itself, and personal keys carry no resource.
    """
    pm_key = PmKeyVerifier(settings, source=client_addr_source) if settings.key_check_url else None
    if not settings.oauth_issuer:
        if pm_key is None:
            raise SettingsError("无法认证任何令牌：请配置 CHATLOG_KEY_CHECK_URL 和 CHATLOG_KEY_CHECK_SECRET"
                                "（个人密钥），或 CHATLOG_OAUTH_ISSUER（OAuth）")
        base_url = settings.public_url or f"http://{settings.http_host}:{settings.http_port}"
        return (
            pm_key,
            AuthSettings(issuer_url=base_url, resource_server_url=None, required_scopes=[SCOPE_READ]),
        )
    audience = settings.oauth_audience or settings.public_url
    if not audience:
        raise SettingsError("oauth_issuer is set but neither oauth_audience nor public_url is; set CHATLOG_PUBLIC_URL")
    verifier = CompositeTokenVerifier(
        pm_key,
        JwtTokenVerifier(
            issuer=settings.oauth_issuer,
            audience=audience,
            jwks_url=settings.oauth_jwks_url,
            jwks_client=jwks_client,
        ),
    )
    return (
        verifier,
        AuthSettings(
            issuer_url=settings.oauth_issuer,
            resource_server_url=settings.public_url,
            required_scopes=[SCOPE_READ],
            validate_token_resource=False,
        ),
    )


def _caller_address(scope: Scope) -> str | None:
    """The caller's address for the key's usage record: Cloudflare and the gateway pass it on in headers
    (same order as pm-assist's ``user_keys.client_address``); otherwise the socket peer. Informational only."""
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    for name in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip"):
        if headers.get(name):
            return headers[name].split(",")[0].strip()
    client = scope.get("client")
    return client[0] if client else None


def client_addr_middleware(app: ASGIApp) -> ASGIApp:
    """Remember each request's client address, so key checks can report it as ``source``."""

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            set_client_addr(_caller_address(scope))
        try:
            await app(scope, receive, send)
        finally:
            set_client_addr(None)

    return wrapped


def create_app(
    settings: Settings | None = None, *, core: Core | None = None, jwks_client: SigningKeySource | None = None
) -> Starlette:
    """The HTTP application: ``/mcp`` (bearer auth) and ``/healthz`` (no auth, no data).

    ``jwks_client`` overrides the JWKS source of the JWT verifier (tests inject one).
    """
    settings = settings or Settings.from_env()
    core = core or Core.open(settings)
    service = ChatlogService(core.store, core.policy, core.state, settings, project_names=core.projects)
    token_verifier, auth = auth_stack(settings, jwks_client=jwks_client)
    server = build_server(service, token_principal, settings=settings, token_verifier=token_verifier, auth=auth)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__})

    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts(settings),
            allowed_origins=allowed_origins(settings),
        ),
        host=settings.http_host,
    )
    session_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(starlette_app: Starlette) -> AsyncIterator[Any]:
        async with session_lifespan(starlette_app) as state:
            async with anyio.create_task_group() as tasks:
                if settings.index_interval > 0:
                    tasks.start_soon(index_loop, core, settings.index_interval)
                if core.projects is not None:
                    tasks.start_soon(projects_loop, core, settings.projects_interval)
                try:
                    yield state
                finally:
                    tasks.cancel_scope.cancel()
        core.close()

    app.router.lifespan_context = lifespan
    app.state.core = core
    app.state.service = service
    return client_addr_middleware(app)


def __getattr__(name: str) -> Any:
    """``chatlog_mcp.app:app`` for ``uvicorn``: built from the environment on first access."""
    if name == "app":
        value = create_app()
        globals()["app"] = value
        return value
    raise AttributeError(name)
