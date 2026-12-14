"""Indexer + SqliteMessageStore: incremental indexing, search, scopes and thread metadata."""

from __future__ import annotations

import sqlite3
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from chatlog_core.directory import ChatloggerDirectory
from chatlog_core.indexer import Indexer
from chatlog_core.model import STATUS_DISSOLVED, ThreadKey
from chatlog_core.sources.feishu_md import FeishuMarkdownSource
from chatlog_core.store.base import MessageFilter, MessageStore, Position, ThreadScope
from chatlog_core.store.sqlite_store import SchemaError, SqliteMessageStore
from chatlog_core.text import parse_moment
from tests.chatlog.archive import FIXTURE_CHAT, Chat, block, copy_fixture, make_chatlogger_db

TZ = timezone(timedelta(hours=8))
ALL = ThreadScope.everything()


class Env:
    def __init__(self, tmp_path: Path, directory: ChatloggerDirectory | None = None) -> None:
        self.cache = tmp_path / "cache"
        self.cache.mkdir()
        self.source = FeishuMarkdownSource(self.cache, tz=TZ)
        self.store = SqliteMessageStore(tmp_path / "index.db")
        self.indexer = Indexer(self.source, self.store, directory)

    def chat(self, chat_id: str, name: str) -> Chat:
        return Chat(self.cache, chat_id, name).create()

    def ids(self, key: str) -> list[str]:
        return [m.msg_id for m in self.store.messages(ALL, MessageFilter(thread=ThreadKey("feishu", key)), limit=1000, newest_first=False)]

    def search(self, *terms: str, scope: ThreadScope = ALL, **flt) -> list[str]:
        return [m.msg_id for m in self.store.search(scope, terms, MessageFilter(**flt), limit=100)]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_store_implements_protocol(env: Env) -> None:
    assert isinstance(env.store, MessageStore)


def test_index_sample_and_rerun_is_a_no_op(env: Env) -> None:
    copy_fixture(env.cache)
    stats = env.indexer.update()
    assert stats.threads_seen == 1 and stats.threads_changed == 1
    assert stats.messages_added == 13 and stats.docs_changed == 1 and not stats.notes
    again = env.indexer.update()
    assert again.threads_changed == 0 and again.messages_added == 0
    (thread,) = env.store.list_threads(ALL)
    assert thread.message_count == 13 and thread.doc_count == 1 and thread.max_seq == 110


def test_incremental_append_and_idempotent_rebuild(env: Env) -> None:
    chat = env.chat("oc_inc", "增量群")
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "第一条"))
    env.indexer.update()
    chat.append(block(2, "om_2", "乙", "2026-12-01 10:01:00", "第二条"))
    stats = env.indexer.update()
    assert stats.messages_added == 1 and stats.threads_rebuilt == 0
    rebuilt = env.indexer.update(rebuild=True)
    assert rebuilt.messages_added == 0 and rebuilt.messages_updated == 0 and rebuilt.messages_removed == 0
    assert env.ids("oc_inc") == ["om_1", "om_2"]


def test_rewrite_replaces_without_duplicates(env: Env) -> None:
    chat = env.chat("oc_heal", "自愈群")
    chat.append(
        block(1, "om_1", "ou_00000000000000000000000000000abc", "2026-12-01 10:00:00", "早上好"),
        block(2, "om_2", "乙", "2026-12-01 10:01:00", "到了"),
    )
    env.indexer.update()
    chat.rewrite("**ou_00000000000000000000000000000abc**", "**甲**")
    stats = env.indexer.update()
    assert stats.threads_rebuilt == 1 and stats.messages_added == 0 and stats.messages_updated == 1
    assert env.ids("oc_heal") == ["om_1", "om_2"]
    assert env.search("早上好") == ["om_1"]
    assert env.search("甲") == ["om_1"], "the healed speaker name is searchable"


def test_rewrite_that_drops_messages_removes_them(env: Env) -> None:
    chat = env.chat("oc_drop", "删减群")
    chat.append(
        block(1, "om_1", "甲", "2026-12-01 10:00:00", "保留"),
        block(2, "om_2", "乙", "2026-12-01 10:01:00", "被删掉的消息"),
    )
    env.indexer.update()
    chat.md.write_text(chat.md.read_text(encoding="utf-8").split("<!-- msg_pos:2")[0], encoding="utf-8", newline="\n")
    stats = env.indexer.update()
    assert stats.messages_removed == 1 and env.ids("oc_drop") == ["om_1"]
    assert env.search("被删掉") == []


def test_unfinished_full_read_never_drops_messages(env: Env) -> None:
    chat = env.chat("oc_mid", "写入中")
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "一"), block(2, "om_2", "乙", "2026-12-01 10:01:00", "二"))
    env.indexer.update()
    # Simulate a rewrite caught half-way: the file is truncated inside the second block.
    content = chat.md.read_text(encoding="utf-8")
    chat.md.write_text(content[: content.index("二")], encoding="utf-8", newline="\n")
    stats = env.indexer.update()
    assert stats.messages_removed == 0 and env.ids("oc_mid") == ["om_1", "om_2"]
    chat.md.write_text(content, encoding="utf-8", newline="\n")
    env.indexer.update()
    assert env.ids("oc_mid") == ["om_1", "om_2"]


def test_rename_updates_the_name_and_keeps_messages(env: Env) -> None:
    chat = env.chat("oc_ren", "旧群名")
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "你好世界"))
    env.indexer.update()
    chat.rename("新群名")
    env.indexer.update()
    (thread,) = env.store.list_threads(ALL)
    assert thread.name == "新群名" and thread.message_count == 1
    assert env.store.list_threads(ALL, name_query="新群")


def test_vanished_archive_is_removed_but_empty_cache_is_not_trusted(env: Env) -> None:
    keep = env.chat("oc_keep", "保留群")
    keep.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "留着"))
    gone = env.chat("oc_gone", "消失群")
    gone.append(block(1, "om_9", "甲", "2026-12-01 10:00:00", "没了"))
    env.indexer.update()
    import shutil

    shutil.rmtree(gone.dir)
    stats = env.indexer.update()
    assert stats.threads_removed == 1 and env.store.thread_keys() == {ThreadKey("feishu", "oc_keep")}

    shutil.rmtree(keep.dir)
    stats = env.indexer.update()
    assert stats.threads_removed == 0 and any("looks empty" in n for n in stats.notes)


def test_only_restricts_the_run(env: Env) -> None:
    a = env.chat("oc_a", "甲群")
    a.append(block(1, "om_a", "甲", "2026-12-01 10:00:00", "甲群消息"))
    b = env.chat("oc_b", "乙群")
    b.append(block(1, "om_b", "乙", "2026-12-01 10:00:00", "乙群消息"))
    stats = env.indexer.update(only=["乙群"])
    assert stats.threads_changed == 1 and env.store.thread_keys() == {ThreadKey("feishu", "oc_b")}
    stats = env.indexer.update(only=["feishu:oc_a"])
    assert stats.threads_changed == 1 and stats.threads_removed == 0
    assert "no archive matches" in env.indexer.update(only=["不存在"]).notes[0]


def test_one_broken_archive_does_not_stop_others(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    good = env.chat("oc_good", "好群")
    good.append(block(1, "om_g", "甲", "2026-12-01 10:00:00", "正常"))
    bad = env.chat("oc_bad", "坏群")
    bad.append(block(1, "om_b", "甲", "2026-12-01 10:00:00", "坏"))
    real_read = env.source.read

    def flaky(item, cursor):
        if item.thread.key.external_id == "oc_bad":
            raise OSError("disk hiccup")
        return real_read(item, cursor)

    monkeypatch.setattr(env.source, "read", flaky)
    stats = env.indexer.update()
    assert stats.threads_changed == 1 and any("disk hiccup" in n for n in stats.notes)
    monkeypatch.setattr(env.source, "read", real_read)
    assert env.indexer.update().threads_changed == 1, "the failed thread is retried next run"


def test_concurrent_indexer_is_detected(env: Env) -> None:
    chat = env.chat("oc_race", "并发群")
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "一"))
    env.indexer.update()
    other = Indexer(env.source, env.store)
    chat.append(block(2, "om_2", "甲", "2026-12-01 10:01:00", "二"))
    (item,) = list(env.source.scan())
    state = env.store.thread_state(item.thread.key)
    batch = env.source.read(item, state.cursor)
    other.update()  # another process wins the race
    result = env.store.apply(batch, source=env.source.name, fingerprint=item.fingerprint, doc_texts={}, expected_cursor=state.cursor)
    assert not result.applied and env.ids("oc_race") == ["om_1", "om_2"]


# ----- search -----


@pytest.fixture
def indexed(env: Env) -> Env:
    copy_fixture(env.cache)
    chat = env.chat("oc_other", "另一个群")
    chat.append(
        block(1, "om_o1", "李雷", "2026-12-02 09:00:00", "感知接口的联调放到下周"),
        block(2, "om_o2", "韩梅梅", "2026-12-03 09:00:00", "OK，C801 标定数据已收到 50% 100%_done"),
    )
    env.indexer.update()
    return env


def test_search_long_terms_use_fts(indexed: Env) -> None:
    assert set(indexed.search("感知接口")) == {"om_a001", "om_o1"}
    assert indexed.search("感知接口", "冻结") == ["om_a001"], "terms are ANDed"
    assert indexed.search("c801") == ["om_o2", "om_a001"], "case-insensitive, newest first"


def test_search_short_terms_use_like(indexed: Env) -> None:
    assert indexed.search("邓总") == ["om_a001"]
    assert indexed.search("👍") == ["om_a009"], "emoji"
    assert indexed.search("OK") == ["om_o2"]
    assert indexed.search("%") == ["om_o2"], "LIKE wildcards are escaped"
    assert indexed.search("_d") == ["om_o2"]
    assert indexed.search("甲乙丙丁") == []


def test_search_matches_sender_names_and_code(indexed: Env) -> None:
    assert indexed.search("韩梅梅") == ["om_o2"]
    assert indexed.search("ERROR timeout") == ["om_a006"]


def test_search_filters(indexed: Env) -> None:
    key = ThreadKey("feishu", FIXTURE_CHAT)
    assert indexed.search("感知接口", thread=key) == ["om_a001"]
    since = parse_moment("2026-12-01", TZ)
    assert indexed.search("感知接口", since=since) == ["om_o1"]
    assert indexed.search("标定", sender="钱多") == ["om_a001"]
    assert indexed.search("忽略", sender="ou_0123456789abcdef0123456789abcdef") == ["om_a008"]


def test_scope_limits_every_query(indexed: Env) -> None:
    other = ThreadKey("feishu", "oc_other")
    scope = ThreadScope.only([other])
    assert indexed.search("感知接口", scope=scope) == ["om_o1"]
    assert indexed.search("感知接口", scope=ThreadScope.only([])) == []
    sample = ThreadKey("feishu", FIXTURE_CHAT)
    assert indexed.store.message(scope, sample, "om_a001") is None
    assert indexed.store.get_thread(scope, sample) is None
    assert indexed.store.get_doc(scope, "Doxcn9QzLm2Wq") is None
    assert indexed.store.get_doc(ThreadScope.only([sample]), "Doxcn9QzLm2Wq") is not None
    assert [t.key for t in indexed.store.list_threads(scope)] == [other]


def test_dissolved_threads_hidden_unless_asked(indexed: Env) -> None:
    other = ThreadKey("feishu", "oc_other")
    indexed.store.set_thread_meta(other, alt_names=(), status=STATUS_DISSOLVED)
    assert indexed.search("感知接口", scope=ThreadScope.only([other])) == []
    assert indexed.search("感知接口", scope=ThreadScope.only([other], include_dissolved=True)) == ["om_o1"]


def test_keyset_pagination_and_neighbors(indexed: Env) -> None:
    key = ThreadKey("feishu", FIXTURE_CHAT)
    flt = MessageFilter(thread=key)
    pages: list[str] = []
    after = None
    while True:
        page = indexed.store.messages(ALL, flt, limit=4, after=after, newest_first=False)
        if not page:
            break
        pages.extend(m.msg_id for m in page)
        after = Position.of(page[-1])
    assert len(pages) == 13 and len(set(pages)) == 13
    target = indexed.store.message(ALL, key, "om_a003")
    earlier, later = indexed.store.neighbors(ALL, target, before=2, after=1)
    assert [m.msg_id for m in earlier] == ["om_a001", "om_a002"] and [m.msg_id for m in later] == ["om_a004"]
    start = indexed.store.seek_seq(ALL, key, 104)
    assert start is not None and start.msg_id == "om_a004"
    assert indexed.store.seek_seq(ALL, key, 999) is None
    from_seq = indexed.store.messages(ALL, flt, limit=3, after=Position.before(start))
    assert [m.seq for m in from_seq] == [104, 105, 106]


def test_docs_are_indexed_and_searchable(indexed: Env) -> None:
    (doc,) = indexed.store.search_docs(ALL, ("标定数据格式",), limit=5)
    assert doc.token == "Doxcn9QzLm2Wq" and doc.url and "example.feishu.cn" in doc.url
    assert indexed.store.search_docs(ALL, ("评审",), limit=5), "short terms work on docs too"


def test_sender_counts_and_stats(indexed: Env) -> None:
    counts = indexed.store.sender_counts(ALL, MessageFilter(thread=ThreadKey("feishu", FIXTURE_CHAT)), limit=3)
    assert counts[0].count >= counts[-1].count and len(counts) == 3
    stats = indexed.store.stats()
    assert stats.threads == 2 and stats.messages == 15 and stats.docs == 1


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    store = SqliteMessageStore(tmp_path / "x.db")
    store.close()
    conn = sqlite3.connect(tmp_path / "x.db")
    conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaError):
        SqliteMessageStore(tmp_path / "x.db")


# ----- chatlogger directory -----


def test_directory_names_status_and_users(tmp_path: Path) -> None:
    db = make_chatlogger_db(
        tmp_path / "chatlogger.db",
        [
            ("ou_alice", "爱丽丝", "oc_a", "甲群（爱丽丝的备注名）", "normal"),
            ("ou_bob", "鲍勃", "oc_a", "甲群", "dissolved_save"),
            ("ou_bob", "鲍勃", "oc_b", "乙群", "exited"),
        ],
    )
    directory = ChatloggerDirectory(db, ttl=0)
    assert directory.threads_of("ou_alice") == frozenset({ThreadKey("feishu", "oc_a")})
    assert directory.threads_of("ou_nobody") == frozenset()
    meta = directory.thread_meta()
    assert meta[ThreadKey("feishu", "oc_a")].status == STATUS_DISSOLVED, "dissolved wins"
    assert set(meta[ThreadKey("feishu", "oc_a")].names) == {"甲群", "甲群（爱丽丝的备注名）"}
    assert meta[ThreadKey("feishu", "oc_b")].status == "exited"
    assert directory.user_name("ou_bob") == "鲍勃"


def test_directory_never_reads_token_columns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = make_chatlogger_db(tmp_path / "chatlogger.db", [("ou_alice", "爱丽丝", "oc_a", "甲群", "normal")])
    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    ChatloggerDirectory(db, ttl=0).threads_of("ou_alice")
    assert statements
    assert not any("token" in s.lower() or "*" in s for s in statements), statements


def test_directory_opens_read_only(tmp_path: Path) -> None:
    db = make_chatlogger_db(tmp_path / "chatlogger.db", [("ou_alice", "爱丽丝", "oc_a", "甲群", "normal")])
    before = db.read_bytes()
    directory = ChatloggerDirectory(db, ttl=0)
    directory.thread_meta()
    directory.threads_of("ou_alice")
    assert db.read_bytes() == before
    assert not (tmp_path / "chatlogger.db-wal").exists()


def test_indexer_syncs_names_and_status_from_directory(tmp_path: Path) -> None:
    db = make_chatlogger_db(tmp_path / "chatlogger.db", [("ou_alice", "爱丽丝", "oc_meta", "备注名", "dissolved")])
    env = Env(tmp_path, ChatloggerDirectory(db, ttl=0))
    env.chat("oc_meta", "群名").append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "元数据"))
    env.indexer.update()
    (thread,) = env.store.list_threads(ALL)
    assert thread.status == STATUS_DISSOLVED and thread.alt_names == ("备注名",)
    assert env.store.list_threads(ALL, name_query="备注")
    assert env.store.list_threads(ThreadScope.everything(include_dissolved=False)) == []
