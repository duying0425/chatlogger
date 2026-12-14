"""Who is calling: token verification and the ``Principal`` of the current request.

HTTP callers authenticate with a bearer token. ``PersonalTokenVerifier`` checks
personal access tokens (``clg_…``) against the state database; ``JwtTokenVerifier``
checks OAuth access tokens (RFC 9068 JWTs signed by the pm-assist Hub);
``CompositeTokenVerifier`` tries them in order. The verified ``AccessToken``
carries the caller's open_id in ``subject`` and an optional chat restriction in
``claims["chats"]``.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any, Protocol

import anyio
import jwt
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier

from chatlog_core.access import Principal, thread_keys
from chatlog_core.model import CHANNEL_FEISHU
from chatlog_core.state import TOKEN_PREFIX, StateStore

log = logging.getLogger("chatlog_mcp.auth")

PrincipalResolver = Callable[[], Principal]
"""Returns the caller of the request being handled."""


class SigningKeySource(Protocol):
    """Resolves a token's ``kid`` to its public signing key (``jwt.PyJWKClient``)."""

    def get_signing_key_from_jwt(self, token: str) -> Any: ...


JWKS_MAX_BYTES = 64 * 1024


class JwksCache:
    """The issuer's public keys, fetched from its JWKS URL and kept in memory.

    Keys are re-fetched after ``lifespan`` seconds, or when a token names an
    unknown ``kid`` — but at most once per ``min_refresh`` seconds, so tokens
    with made-up key ids cannot make every request call the issuer. If a
    re-fetch fails the keys already known stay in use.
    """

    def __init__(
        self,
        url: str,
        *,
        lifespan: float = 300,
        min_refresh: float = 60,
        timeout: float = 5,
        fetch: Callable[[str, float], bytes] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = url
        self.lifespan = lifespan
        self.min_refresh = min_refresh
        self.timeout = timeout
        self._fetch = fetch or _http_get
        self._clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at: float | None = None
        self._lock = threading.Lock()

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        kid = jwt.get_unverified_header(token).get("kid")
        if not isinstance(kid, str) or not kid:
            raise jwt.PyJWKClientError("token has no kid")
        with self._lock:
            now = self._clock()
            age = None if self._fetched_at is None else now - self._fetched_at
            stale = age is None or age >= self.lifespan
            unknown = kid not in self._keys
            if stale or (unknown and age >= self.min_refresh):  # type: ignore[operator]
                self._refresh(now)
            key = self._keys.get(kid)
        if key is None:
            raise jwt.PyJWKClientError(f"unknown kid {kid!r}")
        return key

    def _refresh(self, now: float) -> None:
        try:
            raw = self._fetch(self.url, self.timeout)
            keys = {}
            for jwk in json.loads(raw).get("keys", []):
                if jwk.get("kid") and jwk.get("use", "sig") == "sig":
                    try:
                        keys[jwk["kid"]] = jwt.PyJWK.from_dict(jwk)
                    except jwt.PyJWTError:
                        log.warning("JWKS: skipped key %s that cannot be used", jwk.get("kid"))
            self._keys = keys
        except Exception as exc:  # network or format problem: keep the keys we have
            log.warning("JWKS fetch from %s failed (%s); keeping %d known keys", self.url, type(exc).__name__,
                        len(self._keys))
        self._fetched_at = now


def _http_get(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - configured https URL
        data = response.read(JWKS_MAX_BYTES + 1)
    if len(data) > JWKS_MAX_BYTES:
        raise ValueError("JWKS document too large")
    return data


class PersonalTokenVerifier:
    """``TokenVerifier`` for personal access tokens stored (hashed) in the state database."""

    def __init__(self, state: StateStore) -> None:
        self.state = state

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith(TOKEN_PREFIX):
            return None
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


class _Rejected(Exception):
    """A token our own checks refused; carries the reason category for the log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_REASONS: tuple[tuple[type[BaseException], str], ...] = (
    (jwt.InvalidSignatureError, "bad signature"),
    (jwt.InvalidAlgorithmError, "disallowed algorithm"),
    (jwt.ExpiredSignatureError, "expired"),
    (jwt.InvalidIssuerError, "wrong issuer"),
    (jwt.InvalidAudienceError, "wrong audience"),
    (jwt.MissingRequiredClaimError, "missing required claim"),
    (jwt.DecodeError, "malformed token"),
    (jwt.InvalidTokenError, "invalid token"),
    (jwt.PyJWKClientError, "signing key unavailable"),
)


def _reason(exc: BaseException) -> str:
    for kind, reason in _REASONS:
        if isinstance(exc, kind):
            return reason
    return "invalid token"


class JwtTokenVerifier:
    """``TokenVerifier`` for OAuth access tokens (RFC 9068) signed by the Hub.

    Checks the signature against the Hub's JWKS (with the algorithm of the key the
    ``kid`` names: ES256 or RS256), the ``at+jwt`` header
    type (so ID tokens are not accepted), issuer, audience, expiry (30 s leeway)
    and the required claims. Anything wrong returns ``None`` — the SDK answers
    401 — and logs one line with the reason category, never the token itself.
    """

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str | None = None,
        jwks_client: SigningKeySource | None = None,
    ) -> None:
        self.issuer = issuer
        self.audience = audience
        if jwks_client is None and not jwks_url:
            raise ValueError("JwtTokenVerifier needs jwks_url or jwks_client")
        self.jwks_client = jwks_client or JwksCache(jwks_url)  # type: ignore[arg-type]

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await anyio.to_thread.run_sync(self._verify, token)
        except _Rejected as exc:
            log.info("rejected access token: %s", exc.reason)
            return None
        except (jwt.PyJWTError, ValueError) as exc:
            log.info("rejected access token: %s", _reason(exc))
            return None
        except Exception as exc:  # a bug, not a bad token: still refuse, but say so
            log.warning("access token check failed unexpectedly: %s", type(exc).__name__)
            return None
        client_id = str(claims.get("client_id") or "")
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=str(claims["scope"]).split(),
            expires_at=int(claims["exp"]),  # type: ignore[arg-type]
            subject=str(claims["sub"]),
            resource=self.audience,
            claims={"kind": "oauth", "label": client_id},
        )

    def _verify(self, token: str) -> dict[str, Any]:
        """All checks, including the blocking JWKS lookup (runs in a worker thread)."""
        header = jwt.get_unverified_header(token)
        if str(header.get("typ", "")).lower() != "at+jwt":
            raise _Rejected("not an access token (typ)")
        key = self.jwks_client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=[key.algorithm_name],  # the key decides the algorithm (no alg confusion)
            audience=self.audience,
            issuer=self.issuer,
            leeway=30,
            options={"require": ["exp", "iat", "sub"]},
        )
        if not isinstance(claims.get("scope"), str):
            raise _Rejected("scope claim is not a string")
        if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
            raise _Rejected("sub claim is empty")
        return claims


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
