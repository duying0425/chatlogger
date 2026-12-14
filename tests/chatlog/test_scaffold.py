"""Stage 0: the packages import, settings load, and the protocols have their shape."""

from __future__ import annotations

from pathlib import Path

import pytest

from chatlog_core.access import AccessPolicy, ChatDirectory, ExposureRegistry, Principal, WhitelistPolicy
from chatlog_core.model import ThreadKey
from chatlog_core.settings import Settings, SettingsError
from chatlog_core.sources.base import ChatSource
from chatlog_core.store.base import MessageStore, ThreadScope


def test_settings_defaults_and_overrides(tmp_path: Path) -> None:
    settings = Settings.from_env({"CHATLOG_CACHE_DIR": str(tmp_path / "c"), "CHATLOG_INDEX_DB": str(tmp_path / "i.db")})
    assert settings.cache_dir == tmp_path / "c"
    assert settings.state_db == tmp_path / "chatlog_state.db"
    assert settings.search_default_limit <= settings.search_max_limit
    legacy = Settings.from_env({"LOCAL_CACHE_DIR": str(tmp_path / "legacy"), "DB_PATH": str(tmp_path / "x.db")})
    assert legacy.cache_dir == tmp_path / "legacy" and legacy.source_db == tmp_path / "x.db"


def test_settings_reject_bad_values() -> None:
    with pytest.raises(SettingsError):
        Settings.from_env({"CHATLOG_MAX_CHARS": "abc"})
    with pytest.raises(SettingsError):
        Settings.from_env({"CHATLOG_SEARCH_DEFAULT_LIMIT": "500"})


def test_thread_key_round_trip() -> None:
    key = ThreadKey("feishu", "oc_1")
    assert ThreadKey.parse(str(key)) == key
    assert ThreadKey.parse("wechat:123@chatroom:x").external_id == "123@chatroom:x"
    with pytest.raises(ValueError):
        ThreadKey.parse("oc_1")


def test_scope_narrowing() -> None:
    a, b = ThreadKey("feishu", "oc_a"), ThreadKey("feishu", "oc_b")
    assert ThreadScope.everything().narrowed([a]).keys == {a}
    assert ThreadScope.only([a]).narrowed([b]).is_empty


def test_protocols_are_runtime_checkable() -> None:
    for proto in (ChatSource, MessageStore, AccessPolicy, ChatDirectory, ExposureRegistry):
        assert getattr(proto, "_is_runtime_protocol", False)


def test_whitelist_policy_intersects_all_rules() -> None:
    a, b, c = (ThreadKey("feishu", f"oc_{x}") for x in "abc")

    class Directory:
        def threads_of(self, subject: str) -> frozenset[ThreadKey]:
            return frozenset({a, b}) if subject == "ou_me" else frozenset()

    class Exposure:
        def exposed(self) -> frozenset[ThreadKey]:
            return frozenset({b, c})

    policy = WhitelistPolicy(Directory(), Exposure())
    assert policy.scope(Principal("ou_me", "t")).keys == {b}
    assert policy.scope(Principal("ou_other", "t")).keys == frozenset()
    assert policy.scope(Principal("local:op", "stdio", operator=True)).keys == {b, c}
    assert policy.scope(Principal("ou_me", "t", chats=frozenset({a}))).keys == frozenset()
    assert policy.scope(Principal("ou_me", "t", scopes=frozenset())).keys == frozenset()
