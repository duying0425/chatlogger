"""OAuth access tokens: JWT verification, RFC 9728 metadata and WWW-Authenticate.

The Hub is faked in memory (cryptography ES256 keys); its JWKS is injected into
``create_app`` via ``jwks_client``, so no real authorization server is needed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import replace

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

from chatlog_core.settings import Settings, SettingsError
from chatlog_mcp.app import create_app
from tests.chatlog.archive import ALICE, BOB, FIXTURE_CHAT, OTHER_CHAT, SECRET_CHAT
from tests.chatlog.check_service import FakeCheckService
from tests.chatlog.http_support import HEADERS, INIT, _free_port, call_with_token, serving

ISSUER = "https://hub.example/hub"
CLIENT_ID = "https://claude.ai/connectors/chatlog"


def _b64url(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).rstrip(b"=").decode()


def _thumbprint(jwk: dict) -> str:
    """RFC 7638 thumbprint of an EC public key."""
    canonical = json.dumps({k: jwk[k] for k in ("crv", "kty", "x", "y")}, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(hashlib.sha256(canonical.encode()).digest()).rstrip(b"=").decode()


class Hub:
    """The authorization server's signing key: issues ES256 access tokens (RFC 9068)."""

    def __init__(self) -> None:
        self._private = ec.generate_private_key(ec.SECP256R1())
        public = ECAlgorithm.to_jwk(self._private.public_key(), as_dict=True)
        self.kid = _thumbprint(public)
        self.jwk = {**public, "kid": self.kid, "alg": "ES256", "use": "sig"}

    def sign(self, claims: dict, *, key=None, kid=None, typ="at+jwt", alg="ES256") -> str:
        """A JWT for ``claims``; ``key``/``kid``/``typ``/``alg`` let tests forge broken tokens."""
        headers = {"kid": self.kid if kid is None else kid, "typ": typ}
        return jwt.encode(claims, self._private if key is None else key, algorithm=alg, headers=headers)


class StaticJwks:
    """Answers the verifier's key lookups from the Hub's published key set — no HTTP."""

    def __init__(self, hub: Hub) -> None:
        self._key = jwt.PyJWK.from_dict(hub.jwk)

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        kid = jwt.get_unverified_header(token).get("kid")
        if kid != self._key.key_id:
            raise jwt.PyJWKClientError(f"unknown kid {kid!r}")
        return self._key


def make_claims(aud: str, **overrides: object) -> dict:
    """Valid access-token claims for ``aud``; ``overrides`` replace them."""
    now = int(time.time())
    claims: dict = {
        "iss": ISSUER,
        "sub": ALICE,
        "aud": aud,
        "scope": "chatlog:read",
        "client_id": CLIENT_ID,
        "iat": now,
        "exp": now + 3600,
        "jti": secrets.token_hex(8),
    }
    claims.update(overrides)
    return claims


def unsigned_token(header: dict, claims: dict) -> str:
    """An ``alg: none`` token: header, payload, empty signature."""
    return f"{_b64url(header)}.{_b64url(claims)}."


def oauth_settings(settings, port):
    """World settings with OAuth on, the test server's URL as the resource."""
    return replace(settings, http_port=port, public_url=f"http://127.0.0.1:{port}/mcp", oauth_issuer=ISSUER)


@pytest.fixture
def hub():
    return Hub()


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_jwt_and_pm_keys_side_by_side(world, hub):
    settings, core, _ = world
    port = _free_port()
    aud = f"http://127.0.0.1:{port}/mcp"

    with FakeCheckService(secret="svc-chatlog-secret-0123456789abcdef") as check:
        alice_key = check.add(ALICE, name="爱丽丝")
        revoked_key = check.add(ALICE, reply=check.refuse("密钥已被吊销"))
        settings = replace(settings, key_check_url=check.url, key_check_secret=check.secret)

        app = create_app(oauth_settings(settings, port), core=core, jwks_client=StaticJwks(hub))
        with serving(app, port) as url:
            via_key = call_with_token(url, alice_key, "list_chats", {})
            via_jwt = call_with_token(url, hub.sign(make_claims(aud, sub=ALICE)), "list_chats", {})
            key_view = {c["chat_id"] for c in via_key.structured_content["chats"]}
            jwt_view = {c["chat_id"] for c in via_jwt.structured_content["chats"]}
            assert key_view == jwt_view == {FIXTURE_CHAT, OTHER_CHAT}

            bob = call_with_token(url, hub.sign(make_claims(aud, sub=BOB)), "list_chats", {})
            assert [c["chat_id"] for c in bob.structured_content["chats"]] == [SECRET_CHAT]
            bob_hits = call_with_token(url, hub.sign(make_claims(aud, sub=BOB)), "search_messages", {"query": "感知接口"})
            assert {h["message"]["chat_id"] for h in bob_hits.structured_content["hits"]} == {SECRET_CHAT}

            response = httpx2.post(f"{url}/mcp", json=INIT,
                                   headers={**HEADERS, "Authorization": f"Bearer {revoked_key}"})
            assert response.status_code == 401


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_invalid_jwts_get_401_with_resource_metadata(world, hub):
    settings, core, _ = world
    port = _free_port()
    aud = f"http://127.0.0.1:{port}/mcp"
    attacker = ec.generate_private_key(ec.SECP256R1())
    no_sub = make_claims(aud)
    del no_sub["sub"]
    tokens = {
        "wrong aud": hub.sign(make_claims("https://other.example/mcp")),
        "wrong iss": hub.sign(make_claims(aud, iss="https://evil.example")),
        "expired": hub.sign(make_claims(aud, exp=int(time.time()) - 100)),
        "bad signature": hub.sign(make_claims(aud), key=attacker),
        "unknown kid": hub.sign(make_claims(aud), key=attacker, kid="attacker-key"),
        "wrong typ": hub.sign(make_claims(aud), typ="JWT"),
        "no sub": hub.sign(no_sub),
        "empty sub": hub.sign(make_claims(aud, sub="")),
        "no scope": hub.sign({k: v for k, v in make_claims(aud).items() if k != "scope"}),
        "alg none": unsigned_token({"alg": "none", "kid": hub.kid, "typ": "at+jwt"}, make_claims(aud)),
        "hs256": jwt.encode(make_claims(aud), "attacker-secret-0123456789abcdef", algorithm="HS256",
                            headers={"kid": hub.kid, "typ": "at+jwt"}),
    }

    app = create_app(oauth_settings(settings, port), core=core, jwks_client=StaticJwks(hub))
    with serving(app, port) as url:
        metadata = f"{url}/.well-known/oauth-protected-resource/mcp"
        for name, token in tokens.items():
            response = httpx2.post(f"{url}/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"})
            assert response.status_code == 401, name
            assert f'resource_metadata="{metadata}"' in response.headers.get("WWW-Authenticate", ""), name


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_jwt_without_read_scope_is_403(world, hub):
    settings, core, _ = world
    port = _free_port()
    token = hub.sign(make_claims(f"http://127.0.0.1:{port}/mcp", scope="chatlog:write profile"))

    app = create_app(oauth_settings(settings, port), core=core, jwks_client=StaticJwks(hub))
    with serving(app, port) as url:
        response = httpx2.post(f"{url}/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"})
        assert response.status_code == 403
        assert 'error="insufficient_scope"' in response.headers.get("WWW-Authenticate", "")


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_protected_resource_metadata_is_public(world, hub):
    settings, core, _ = world
    port = _free_port()
    aud = f"http://127.0.0.1:{port}/mcp"

    app = create_app(oauth_settings(settings, port), core=core, jwks_client=StaticJwks(hub))
    with serving(app, port) as url:
        response = httpx2.get(f"{url}/.well-known/oauth-protected-resource/mcp")
        assert response.status_code == 200
        body = response.json()
        assert body["resource"] == aud
        assert body["authorization_servers"] == [ISSUER]
        assert "chatlog:read" in body["scopes_supported"]


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_without_oauth_the_metadata_path_is_404(world):
    """No OAuth issuer (personal keys only): the protected-resource metadata is not published."""
    settings, core, _ = world
    port = _free_port()
    with FakeCheckService(secret="svc-chatlog-secret-0123456789abcdef") as check:
        settings = replace(settings, http_port=port, key_check_url=check.url, key_check_secret=check.secret)
        with serving(create_app(settings, core=core), port) as url:
            assert httpx2.get(f"{url}/.well-known/oauth-protected-resource/mcp").status_code == 404
            assert httpx2.get(f"{url}/healthz").status_code == 200


def test_oauth_settings():
    with pytest.raises(SettingsError):
        Settings.from_env({"CHATLOG_OAUTH_ISSUER": ISSUER})
    public = "https://chatlog.example.com/mcp"
    settings = Settings.from_env({"CHATLOG_OAUTH_ISSUER": ISSUER, "CHATLOG_PUBLIC_URL": public})
    assert settings.oauth_jwks_url == "https://hub.example/hub/oauth/jwks"
    assert settings.oauth_audience == public
    override = Settings.from_env({"CHATLOG_OAUTH_ISSUER": ISSUER, "CHATLOG_PUBLIC_URL": public,
                                  "CHATLOG_OAUTH_JWKS_URL": "https://hub.example/other/jwks"})
    assert override.oauth_jwks_url == "https://hub.example/other/jwks"


# ----- the JWKS cache -----


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_jwks_cache_throttles_refetches_and_keeps_keys_on_failure(hub):
    from chatlog_mcp.auth import JwksCache

    calls = []
    fail = {"on": False}

    def fetch(url, timeout):
        calls.append((url, timeout))
        if fail["on"]:
            raise OSError("hub down")
        return json.dumps({"keys": [hub.jwk]}).encode()

    clock = Clock()
    cache = JwksCache("https://hub.example/hub/oauth/jwks", fetch=fetch, clock=clock, lifespan=300, min_refresh=60)
    good = hub.sign(make_claims("https://x/mcp"))
    assert cache.get_signing_key_from_jwt(good).key_id == hub.kid and len(calls) == 1
    cache.get_signing_key_from_jwt(good)
    assert len(calls) == 1  # cached

    stranger = hub.sign(make_claims("https://x/mcp"), kid="made-up")
    for _ in range(5):  # unknown kids within min_refresh do not reach the issuer
        with pytest.raises(jwt.PyJWKClientError):
            cache.get_signing_key_from_jwt(stranger)
    assert len(calls) == 1
    clock.now += 61
    with pytest.raises(jwt.PyJWKClientError):
        cache.get_signing_key_from_jwt(stranger)
    assert len(calls) == 2  # one re-fetch after min_refresh

    fail["on"] = True
    clock.now += 400  # stale, and the issuer is down: known keys stay usable
    assert cache.get_signing_key_from_jwt(good).key_id == hub.kid
    assert len(calls) == 3

    no_kid = jwt.encode(make_claims("https://x/mcp"), hub._private, algorithm="ES256", headers={"typ": "at+jwt"})
    with pytest.raises(jwt.PyJWKClientError):
        cache.get_signing_key_from_jwt(no_kid)


def test_jwks_cache_fetches_over_http(hub):
    import http.server
    import threading

    from chatlog_mcp.auth import JwksCache, JwtTokenVerifier

    body = json.dumps({"keys": [hub.jwk]}).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/hub/oauth/jwks"
        verifier = JwtTokenVerifier(issuer=ISSUER, audience="https://x/mcp", jwks_url=url)
        assert isinstance(verifier.jwks_client, JwksCache)
        import anyio

        access = anyio.run(verifier.verify_token, hub.sign(make_claims("https://x/mcp")))
        assert access is not None and access.subject == ALICE and access.scopes == ["chatlog:read"]
        assert access.client_id == CLIENT_ID and access.resource == "https://x/mcp"
        rs256_label = hub.sign(make_claims("https://x/mcp"), alg="ES256")
        forged = rs256_label.split(".")
        forged[0] = _b64url({"alg": "RS256", "kid": hub.kid, "typ": "at+jwt"})
        assert anyio.run(verifier.verify_token, ".".join(forged)) is None  # alg comes from the key, not the token
    finally:
        server.shutdown()
