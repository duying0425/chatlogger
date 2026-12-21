"""pm-assist personal keys (``pk_…``): the ``PmKeyVerifier`` and the check-endpoint contract.

The check endpoint is faked either with a local HTTP server (``FakeCheckService``)
or an injected ``fetch`` callable, as in ``http_support``; no real service is contacted.
"""

from __future__ import annotations

import secrets
from dataclasses import replace

import httpx2
import pytest

from chatlog_core.settings import Settings, SettingsError
from chatlog_mcp.app import create_app
from tests.chatlog.archive import ALICE, BOB, FIXTURE_CHAT, OTHER_CHAT, SECRET_CHAT
from tests.chatlog.check_service import FakeCheckService
from tests.chatlog.http_support import HEADERS, INIT, _free_port, call_with_token, serving


def _key() -> str:
    return "pk_" + secrets.token_urlsafe(32)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def key_settings(world):
    """Settings plus a fake check service; yields ``(settings, check)``."""
    with FakeCheckService(secret="svc-chatlog-secret-0123456789abcdef") as check:
        settings, _, _ = world
        yield replace(settings, key_check_url=check.url, key_check_secret=check.secret), check


# ----- the verifier itself (injected fetch) -----


@pytest.fixture
def verifier(key_settings):
    from chatlog_mcp.auth import PmKeyVerifier

    settings, _ = key_settings
    calls = []

    def reply_for(key: str) -> object:
        if key == "pk_raise":
            return OSError("business down")
        if key == "pk_refuse":
            return {"ok": False, "reason": "密钥无效"}
        if key == "pk_no_openid":
            return {"ok": True, "open_id": "", "account": "u_1", "name": "n", "key": "pk_…", "scopes": ["chatlog.read"]}
        return {"ok": True, "open_id": ALICE, "account": "u_1", "name": "爱丽丝",
                "key": "pk_abcd1234…", "scopes": ["chatlog.read"]}

    def fetch(url, secret, body, timeout):
        calls.append((url, secret, body, timeout))
        reply = reply_for(body["key"])
        if isinstance(reply, Exception):
            raise reply
        return reply

    clock = Clock()
    return PmKeyVerifier(settings, source=lambda: "10.1.2.3:44444", fetch=fetch, clock=clock), calls, clock


def test_pm_key_verifier_returns_access_token_for_ok_reply(verifier):
    import anyio

    verifier, calls, _ = verifier
    key = _key()
    access = anyio.run(verifier.verify_token, key)
    assert access is not None
    assert access.subject == ALICE
    assert access.scopes == ["chatlog:read"]
    assert access.client_id == "pk:pk_abcd1234…"
    assert access.claims == {"kind": "pm-key"}
    assert calls[0][2] == {"key": key, "scope": "chatlog.read", "source": "10.1.2.3:44444"}


def test_pm_key_verifier_caches_ok_for_60s_and_refused_for_10s(verifier):
    import anyio

    verifier, calls, clock = verifier
    ok = _key()
    refused = "pk_refuse"

    assert anyio.run(verifier.verify_token, ok) is not None
    assert anyio.run(verifier.verify_token, ok) is not None
    assert len(calls) == 1, "second call within 60 s is served from cache"

    assert anyio.run(verifier.verify_token, refused) is None
    assert anyio.run(verifier.verify_token, refused) is None
    assert len(calls) == 2, "refusals are cached too"

    clock.now += 11  # past the refusal TTL, still inside the ok TTL
    assert anyio.run(verifier.verify_token, refused) is None
    assert len(calls) == 3
    assert anyio.run(verifier.verify_token, ok) is not None
    assert len(calls) == 3, "ok entry still cached at 11 s"

    clock.now += 50  # 61 s since the first check: the ok entry has expired too
    assert anyio.run(verifier.verify_token, ok) is not None
    assert len(calls) == 4


def test_pm_key_verifier_does_not_cache_network_errors(verifier):
    import anyio

    verifier, calls, _ = verifier
    assert anyio.run(verifier.verify_token, "pk_raise") is None
    assert anyio.run(verifier.verify_token, "pk_raise") is None
    assert len(calls) == 2, "each failing check hits the endpoint again"

    # an ok reply without an open_id is a refusal, cached for the short TTL
    assert anyio.run(verifier.verify_token, "pk_no_openid") is None
    assert anyio.run(verifier.verify_token, "pk_no_openid") is None
    assert len(calls) == 3


def test_pm_key_verifier_needs_url_and_secret(key_settings):
    from chatlog_mcp.auth import PmKeyVerifier

    settings, _ = key_settings
    with pytest.raises(ValueError):
        PmKeyVerifier(replace(settings, key_check_secret=None))


def test_pk_without_check_config_is_always_refused(world):
    """No key-check URL configured: ``pk_`` tokens are refused (a JWT verifier stays in charge)."""
    from chatlog_mcp.auth import PmKeyVerifier

    settings, _, _ = world
    with pytest.raises(ValueError):
        PmKeyVerifier(replace(settings, key_check_url=None))
    with pytest.raises(SettingsError):
        create_app(replace(settings, http_port=_free_port()), core=world[1])


# ----- settings pairing -----


def test_key_check_settings_must_be_paired():
    with pytest.raises(SettingsError):
        Settings.from_env({"CHATLOG_KEY_CHECK_URL": "http://business:8000/api/keys/check"})
    with pytest.raises(SettingsError):
        Settings.from_env({"CHATLOG_KEY_CHECK_SECRET": "svc-secret"})
    both = Settings.from_env({
        "CHATLOG_KEY_CHECK_URL": "http://business:8000/api/keys/check",
        "CHATLOG_KEY_CHECK_SECRET": "svc-secret",
    })
    assert both.key_check_url == "http://business:8000/api/keys/check"
    assert both.key_check_secret == "svc-secret"


# ----- over HTTP: visibility, 401s, cache behaviour -----


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_pk_key_sees_the_persons_chats_and_refused_keys_get_401(key_settings, world):
    settings, check = key_settings
    port = _free_port()
    alice_key = check.add(ALICE, name="爱丽丝")
    bob_key = check.add(BOB, name="鲍勃")
    refused_key = check.add(ALICE, reply=check.refuse("密钥已被吊销"))

    with serving(create_app(replace(settings, http_port=port), core=world[1]), port) as url:
        chats = call_with_token(url, alice_key, "list_chats", {})
        assert {c["chat_id"] for c in chats.structured_content["chats"]} == {FIXTURE_CHAT, OTHER_CHAT}
        bob = call_with_token(url, bob_key, "list_chats", {})
        assert [c["chat_id"] for c in bob.structured_content["chats"]] == [SECRET_CHAT]

        response = httpx2.post(f"{url}/mcp", json=INIT,
                               headers={**HEADERS, "Authorization": f"Bearer {refused_key}"})
        assert response.status_code == 401
        response = httpx2.post(f"{url}/mcp", json=INIT,
                               headers={**HEADERS, "Authorization": "Bearer pk_made-up"})
        assert response.status_code == 401


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_pk_results_are_cached_across_requests(key_settings, world):
    """Within 60 s only the first MCP call reaches the check endpoint."""
    settings, check = key_settings
    port = _free_port()
    alice_key = check.add(ALICE, name="爱丽丝")

    with serving(create_app(replace(settings, http_port=port), core=world[1]), port) as url:
        for _ in range(3):
            chats = call_with_token(url, alice_key, "list_chats", {})
            assert chats.structured_content["chats"]
        assert len([c for c in check.calls if c.key == alice_key]) == 1


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_check_service_down_refuses_without_caching(world):
    """The check endpoint unreachable: every call is refused and retried (no cache)."""
    settings, _, _ = world
    port = _free_port()
    dead = FakeCheckService(secret="svc")
    dead.start()  # grab a port, then stop listening to simulate the service being down
    dead_url = dead.url
    dead.stop()
    settings = replace(settings, http_port=port, key_check_url=dead_url, key_check_secret="svc")

    with serving(create_app(settings, core=world[1]), port) as url:
        for _ in range(2):
            response = httpx2.post(f"{url}/mcp", json=INIT,
                                   headers={**HEADERS, "Authorization": "Bearer pk_anykey"})
            assert response.status_code == 401


@pytest.mark.env(CHATLOG_INDEX_INTERVAL="0")
def test_wrong_service_secret_is_refused(key_settings, world):
    """The check endpoint answers 'unknown service' for a wrong service secret: callers get 401."""
    settings, check = key_settings
    port = _free_port()
    alice_key = check.add(ALICE, name="爱丽丝")
    settings = replace(settings, http_port=port, key_check_secret="wrong-service-secret")

    with serving(create_app(settings, core=world[1]), port) as url:
        response = httpx2.post(f"{url}/mcp", json=INIT,
                               headers={**HEADERS, "Authorization": f"Bearer {alice_key}"})
        assert response.status_code == 401


def test_client_addr_source_defaults_to_empty():
    from chatlog_mcp.auth import client_addr_source

    assert client_addr_source() == ""


def test_set_client_addr_roundtrip():
    import anyio

    from chatlog_mcp.auth import client_addr_source, set_client_addr

    async def go():
        set_client_addr("1.2.3.4:9999")
        return client_addr_source()

    assert anyio.run(go) == "1.2.3.4:9999"
