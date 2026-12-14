"""StateStore (whitelist, tokens, audit) and the operator CLI."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from chatlog_core.access import SCOPE_READ, Principal, WhitelistPolicy
from chatlog_core.cli import main
from chatlog_core.directory import ChatloggerDirectory
from chatlog_core.model import ThreadKey
from chatlog_core.runtime import Core
from chatlog_core.settings import Settings
from chatlog_core.state import TOKEN_PREFIX, AuditEntry, StateStore
from tests.chatlog.archive import FIXTURE_CHAT, Chat, block, copy_fixture, make_chatlogger_db

A = ThreadKey("feishu", "oc_a")
B = ThreadKey("feishu", "oc_b")


@pytest.fixture
def state(tmp_path: Path) -> StateStore:
    return StateStore(tmp_path / "state.db")


def test_whitelist_is_closed_by_default(state: StateStore) -> None:
    assert state.exposed() == frozenset() and state.exposure() == []


def test_expose_and_close_keep_history(state: StateStore) -> None:
    state.set_exposure(A, True, note="项目群", actor="cli")
    state.set_exposure(B, True)
    assert state.exposed() == {A, B}
    state.set_exposure(B, False)
    assert state.exposed() == {A}
    entries = {e.key: e for e in state.exposure()}
    assert entries[A].note == "项目群" and entries[A].updated_by == "cli"
    assert not entries[B].exposed, "closing keeps the row"
    state.set_exposure(A, False)
    assert {e.key: e for e in state.exposure()}[A].note == "项目群", "note survives when not given"


def test_tokens_are_hashed_and_verifiable(state: StateStore, tmp_path: Path) -> None:
    record, secret = state.create_token("ou_alice", label="Claude Code", chats=[A])
    assert secret.startswith(TOKEN_PREFIX)
    assert secret.encode() not in (tmp_path / "state.db").read_bytes()
    found = state.verify_token(secret)
    assert found is not None and found.subject == "ou_alice" and found.chats == {A}
    assert found.scopes == {SCOPE_READ} and found.last_used_at is not None
    assert state.verify_token(secret + "x") is None
    assert state.verify_token("eyJhbGciOi.not.a.pat") is None
    assert state.revoke_token(record.id) and not state.revoke_token(record.id)
    assert state.verify_token(secret) is None
    assert state.tokens() == [] and len(state.tokens(include_inactive=True)) == 1


def test_expired_token_is_rejected(state: StateStore) -> None:
    _, secret = state.create_token("ou_alice", expires_at=int(time.time()) - 1)
    assert state.verify_token(secret) is None


def test_audit_log_and_purge(state: StateStore) -> None:
    state.audit(AuditEntry("ou_alice", "codex", "search_messages", {"query": "接口"}, ("feishu:oc_a",), 3))
    state.audit(AuditEntry("ou_alice", "codex", "list_chats", {}, ts=int((time.time() - 200 * 86400) * 1000)))
    recent = state.recent_audit()
    assert recent[0].action == "list_chats" and recent[1].args == {"query": "接口"}
    assert state.purge_audit(older_than_days=90) == 1 and len(state.recent_audit()) == 1


def test_policy_combines_whitelist_user_and_token(state: StateStore, tmp_path: Path) -> None:
    db = make_chatlogger_db(
        tmp_path / "chatlogger.db",
        [("ou_alice", "爱丽丝", "oc_a", "甲群", "normal"), ("ou_alice", "爱丽丝", "oc_b", "乙群", "normal")],
    )
    policy = WhitelistPolicy(ChatloggerDirectory(db, ttl=0), state)
    alice = Principal("ou_alice", "test")
    assert policy.scope(alice, include_dissolved=False).is_empty, "nothing exposed yet"
    state.set_exposure(A, True)
    state.set_exposure(ThreadKey("feishu", "oc_c"), True)
    assert policy.scope(alice, include_dissolved=False).keys == {A}, "only chats alice configured"
    assert policy.scope(Principal("ou_bob", "test"), include_dissolved=False).is_empty
    limited = Principal("ou_alice", "test", chats=frozenset({B}))
    assert policy.scope(limited, include_dissolved=False).is_empty, "token limited to an unexposed chat"
    operator = Principal("local", "stdio", operator=True)
    assert policy.scope(operator, include_dissolved=False).keys == {A, ThreadKey("feishu", "oc_c")}


# ----- CLI -----


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "cache"
    cache.mkdir()
    copy_fixture(cache)
    make_chatlogger_db(tmp_path / "chatlogger.db", [("ou_alice", "爱丽丝", FIXTURE_CHAT, "星河测试群", "normal")])
    monkeypatch.setenv("CHATLOG_CACHE_DIR", str(cache))
    monkeypatch.setenv("CHATLOG_SOURCE_DB", str(tmp_path / "chatlogger.db"))
    monkeypatch.setenv("CHATLOG_INDEX_DB", str(tmp_path / "out" / "index.db"))
    monkeypatch.setenv("CHATLOG_STATE_DB", str(tmp_path / "out" / "state.db"))
    return cache


def test_cli_index_stats_search_expose_check(cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["index"]) == 0
    assert "消息新增 13" in capsys.readouterr().out

    assert main(["stats"]) == 0
    out = capsys.readouterr().out
    assert "星河测试群" in out and "未开放" in out

    assert main(["search", "感知接口"]) == 0
    out = capsys.readouterr().out
    assert "om_a001" in out and "共 1 条" in out

    assert main(["search", "感知接口", "--as", "ou_alice"]) == 0
    assert "共 0 条" in capsys.readouterr().out, "not exposed yet"

    assert main(["expose", "on", "星河测试群", "--note", "测试"]) == 0
    assert "已开放" in capsys.readouterr().out
    assert main(["search", "感知接口", "--as", "ou_alice"]) == 0
    assert "共 1 条" in capsys.readouterr().out
    assert main(["expose", "list"]) == 0
    assert "开放" in capsys.readouterr().out

    assert main(["check", "--sample", "10", "--seed", "1"]) == 0
    out = capsys.readouterr().out
    assert "0 个数量不符" in out and "命中 10/10" in out


def test_cli_reports_unknown_chat_and_bad_time(cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main(["index"])
    capsys.readouterr()
    assert main(["expose", "on", "没有这个群"]) == 2
    assert "找不到会话" in capsys.readouterr().err
    assert main(["search", "接口", "--since", "上个月"]) == 2


def test_cli_check_detects_missing_messages(cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main(["index"])
    chat = Chat(cli_env, "oc_new", "新群").create()
    chat.append(block(1, "om_n1", "甲", "2026-12-01 10:00:00", "还没索引"))
    capsys.readouterr()
    assert main(["check", "--sample", "3"]) == 1
    assert "数量不符 oc_new" in capsys.readouterr().out


def test_cli_token_create_list_revoke(cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main(["index"])
    capsys.readouterr()
    assert main(["token", "create", "--user", "ou_alice", "--label", "Claude Code", "--chats", "星河测试群"]) == 0
    out = capsys.readouterr().out
    secret = out.strip().splitlines()[-1]
    assert secret.startswith("clg_") and "#1" in out

    core = Core.open(Settings.from_env())
    try:
        record = core.state.verify_token(secret)
        assert record is not None and record.subject == "ou_alice"
        assert record.chats == frozenset({ThreadKey("feishu", "oc_f1a2b3c4d5e6")})
        assert record.expires_at and record.expires_at - time.time() > 89 * 86400
    finally:
        core.close()

    assert main(["token", "list"]) == 0
    listing = capsys.readouterr().out
    assert "#1 有效 ou_alice Claude Code" in listing and secret not in listing

    assert main(["token", "revoke", "1"]) == 0
    capsys.readouterr()
    assert main(["token", "list"]) == 0
    assert "没有令牌" in capsys.readouterr().out
    assert main(["token", "list", "--all"]) == 0
    assert "已吊销" in capsys.readouterr().out
    assert main(["token", "revoke", "1"]) == 2
    assert main(["token", "create"]) == 2
    assert main(["token", "create", "--user", "ou_alice", "--expires", "soon"]) == 2
