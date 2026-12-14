"""Who is calling: token verification and the ``Principal`` of the current request.

HTTP callers authenticate with a bearer token. ``PersonalTokenVerifier`` checks
personal access tokens (``clg_…``) against the state database; stage 3 adds a
JWT verifier for OAuth access tokens next to it (``CompositeTokenVerifier``).
The verified ``AccessToken`` carries the caller's open_id in ``subject`` and an
optional chat restriction in ``claims["chats"]``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier

from chatlog_core.access import Principal, thread_keys
from chatlog_core.model import CHANNEL_FEISHU
from chatlog_core.state import StateStore

PrincipalResolver = Callable[[], Principal]
"""Returns the caller of the request being handled."""


class PersonalTokenVerifier:
    """``TokenVerifier`` for personal access tokens stored (hashed) in the state database."""

    def __init__(self, state: StateStore) -> None:
        self.state = state

    async def verify_token(self, token: str) -> AccessToken | None:
        record = await anyio.to_thread.run_sync(self.state.verify_token, token)
        if record is None:
            return None
        claims: dict[str, object] = {"kind": "pat", "label": record.label}
        if record.chats is not None:
            claims["chats"] = sorted(str(key) for key in record.chats)
        return AccessToken(
            token=token,
            client_id=f"pat:{record.id}",
            scopes=sorted(record.scopes),
            expires_at=record.expires_at,
            subject=record.subject,
            claims=claims,
        )


class CompositeTokenVerifier:
    """Tries several verifiers in order; the first that accepts the token wins."""

    def __init__(self, verifiers: Sequence[TokenVerifier]) -> None:
        self.verifiers = tuple(verifiers)

    async def verify_token(self, token: str) -> AccessToken | None:
        for verifier in self.verifiers:
            access = await verifier.verify_token(token)
            if access is not None:
                return access
        return None


def principal_from_token(access: AccessToken) -> Principal:
    """The ``Principal`` an access token stands for."""
    claims = access.claims or {}
    raw_chats = claims.get("chats")
    chats = None
    if isinstance(raw_chats, list | tuple):
        chats = thread_keys((str(c) for c in raw_chats), default_channel=CHANNEL_FEISHU)
    client = str(claims.get("label") or access.client_id)
    return Principal(subject=access.subject or access.client_id, client=client, scopes=frozenset(access.scopes),
                     chats=chats)


def token_principal() -> Principal:
    """Resolver for HTTP: the authenticated token of this request (the auth middleware guarantees one)."""
    access = get_access_token()
    if access is None:
        raise PermissionError("request is not authenticated")
    return principal_from_token(access)


def local_principal(open_id: str | None) -> PrincipalResolver:
    """Resolver for stdio: the person running the process.

    With ``CHATLOG_LOCAL_OPEN_ID`` set, that person's configured chats apply;
    otherwise the local operator sees every chat on the whitelist.
    """
    principal = (
        Principal(subject=open_id, client="stdio")
        if open_id
        else Principal(subject="local-operator", client="stdio", operator=True)
    )
    return lambda: principal
