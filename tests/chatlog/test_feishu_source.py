"""FeishuMarkdownSource: parsing chatlogger's archive format and incremental reads."""

from __future__ import annotations

import importlib
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from chatlog_core.model import KIND_FILE, KIND_IMAGE, KIND_SYSTEM, KIND_TEXT, ThreadKey
from chatlog_core.sources.base import ChatSource
from chatlog_core.sources.feishu_md import FeishuMarkdownSource
from chatlog_core.text import format_ms
from tests.chatlog.archive import FIXTURE_CHAT, Chat, block, copy_fixture

TZ = timezone(timedelta(hours=8))


@pytest.fixture
def source(tmp_path: Path) -> FeishuMarkdownSource:
    return FeishuMarkdownSource(tmp_path, tz=TZ)


def read_all(source: FeishuMarkdownSource):
    (item,) = list(source.scan())
    return item, source.read(item, None)


def test_is_a_chat_source(source: FeishuMarkdownSource) -> None:
    assert isinstance(source, ChatSource)


def test_parses_the_sample_archive(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    copy_fixture(tmp_path)
    item, batch = read_all(source)
    assert item.thread.key == ThreadKey("feishu", FIXTURE_CHAT)
    assert batch.thread.name == "星河测试群"
    assert batch.reset and batch.complete and not batch.notes
    messages = batch.messages
    assert len(messages) == 13
    assert [m.ordinal for m in messages] == list(range(13))

    first, duplicate, joined = messages[:3]
    assert first.msg_id.startswith("h_") and first.seq is None
    assert duplicate.msg_id == f"{first.msg_id}-2", "identical blocks without ids stay distinct"
    assert joined.kind == KIND_SYSTEM and joined.sender_name == "系统"

    by_id = {m.msg_id: m for m in messages}
    a1 = by_id["om_a001"]
    assert a1.seq == 101 and a1.sender_name == "钱多多"
    assert format_ms(a1.ts, TZ) == "2026-11-17 16:30:12"
    assert a1.ts == int(datetime(2026, 11, 17, 8, 30, 12, tzinfo=timezone.utc).timestamp() * 1000)

    doc_msg = by_id["om_a002"]
    assert "[📄缓存]" not in doc_msg.text and "接口评审纪要" in doc_msg.text
    (ref,) = doc_msg.doc_refs
    assert ref.token == "Doxcn9QzLm2Wq" and ref.url and ref.snapshot_ref == "assets/docs/接口评审纪要_Doxcn9QzLm2Wq.md"

    image = by_id["om_a003"]
    assert image.kind == KIND_IMAGE
    (att,) = image.attachments
    assert att.available and att.size == len(b"PNG-FAKE")

    pdf = by_id["om_a004"]
    assert pdf.kind == KIND_FILE and pdf.attachments[0].name == "需求说明.pdf" and pdf.attachments[0].available
    skipped = by_id["om_a005"]
    assert skipped.kind == KIND_FILE, "the skipped-attachment note does not change the kind"
    assert not skipped.attachments[0].available

    code = by_id["om_a006"]
    assert "假装是发言人" in code.text and "上面不是新消息" in code.text, "a header inside a code block is body text"

    assert by_id["om_a008"].sender_id == "ou_0123456789abcdef0123456789abcdef"
    assert "内部备注" not in by_id["om_a009"].text_md, "HTML comments are dropped"
    assert by_id["om_a010"].kind == KIND_SYSTEM

    (doc,) = batch.docs
    assert doc.token == "Doxcn9QzLm2Wq" and doc.title == "接口评审纪要"
    assert "感知接口冻结" in source.load_doc(item, doc)


def test_incremental_read_returns_only_new_blocks(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    chat = Chat(tmp_path, "oc_inc001", "增量群").create()
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "第一条"))
    item, first = read_all(source)
    assert [m.msg_id for m in first.messages] == ["om_1"]

    chat.append(block(2, "om_2", "乙", "2026-12-01 10:01:00", "第二条"), block(3, "om_3", "甲", "2026-12-01 10:02:00", "第三条"))
    (item,) = list(source.scan())
    second = source.read(item, first.cursor)
    assert not second.reset
    assert [(m.msg_id, m.ordinal) for m in second.messages] == [("om_2", 1), ("om_3", 2)]

    (item,) = list(source.scan())
    third = source.read(item, second.cursor)
    assert third.messages == [] and not third.reset and third.cursor == second.cursor


def test_half_written_block_waits_for_next_run(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    chat = Chat(tmp_path, "oc_half01", "半条群").create()
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "完整的一条"))
    item, first = read_all(source)
    chat.append_raw("<!-- msg_pos:2 msg_id:om_2 -->\n**乙** &nbsp; `2026-12-01 10:01:00`\n\n写到一半")
    (item,) = list(source.scan())
    partial = source.read(item, first.cursor)
    assert partial.messages == [] and not partial.reset
    assert not partial.complete and any("still being written" in n for n in partial.notes)
    assert partial.cursor == first.cursor

    chat.append_raw("的消息\n\n---\n\n")
    (item,) = list(source.scan())
    rest = source.read(item, partial.cursor)
    assert not rest.reset and rest.complete
    (m,) = rest.messages
    assert m.msg_id == "om_2" and m.text == "写到一半的消息" and m.ordinal == 1


def test_full_read_of_an_unfinished_file_is_repeated(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    """A file caught mid-rewrite is read in full again, never resumed from the middle."""
    chat = Chat(tmp_path, "oc_half02", "重写中").create()
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "第一条"))
    chat.append_raw("<!-- msg_pos:2 msg_id:om_2 -->\n**乙** &nbsp; `2026-12-01 10:01:00`\n")
    item, batch = read_all(source)
    assert batch.reset and not batch.complete and [m.msg_id for m in batch.messages] == ["om_1"]
    assert batch.cursor["offset"] == 0
    chat.append_raw("\n补完\n\n---\n\n")
    (item,) = list(source.scan())
    again = source.read(item, batch.cursor)
    assert again.reset and again.complete and [m.msg_id for m in again.messages] == ["om_1", "om_2"]


def test_rewritten_file_is_read_again_from_the_start(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    chat = Chat(tmp_path, "oc_heal01", "自愈群").create()
    chat.append(
        block(1, "om_1", "ou_00000000000000000000000000000abc", "2026-12-01 10:00:00", "早"),
        block(2, "om_2", "乙", "2026-12-01 10:01:00", "到"),
    )
    item, first = read_all(source)
    chat.rewrite("**ou_00000000000000000000000000000abc**", "**甲**")
    (item,) = list(source.scan())
    again = source.read(item, first.cursor)
    assert again.reset
    assert [m.sender_name for m in again.messages] == ["甲", "乙"]


def test_text_appended_into_an_indexed_block_forces_full_read(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    chat = Chat(tmp_path, "oc_cont01", "续写群").create()
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "第一条"))
    item, first = read_all(source)
    chat.append_raw("不是新消息的一段文字\n\n")
    chat.append(block(2, "om_2", "乙", "2026-12-01 10:01:00", "第二条"))
    (item,) = list(source.scan())
    again = source.read(item, first.cursor)
    assert again.reset and [m.msg_id for m in again.messages] == ["om_1", "om_2"]


def test_rename_keeps_the_thread_key(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    chat = Chat(tmp_path, "oc_rename1", "旧名").create()
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "你好"))
    item, first = read_all(source)
    chat.rename("新名")
    (item2,) = list(source.scan())
    assert item2.thread.key == item.thread.key and item2.thread.name == "新名"
    batch = source.read(item2, first.cursor)
    assert batch.reset and batch.thread.name == "新名", "a new path means a full read"


def test_scan_skips_dirs_without_archive_and_prefers_newer_duplicate(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    (tmp_path / "空目录_oc_empty1").mkdir()
    (tmp_path / "loose.md").write_text("not a chat", encoding="utf-8")
    Chat(tmp_path, "oc_dup001", "甲名").create()
    newer = Chat(tmp_path, "oc_dup001", "乙名").create()
    import os

    os.utime(newer.md, (newer.md.stat().st_atime, newer.md.stat().st_mtime + 100))
    (item,) = list(source.scan())
    assert item.thread.name == "乙名"


def test_missing_cache_dir_scans_empty(tmp_path: Path) -> None:
    assert list(FeishuMarkdownSource(tmp_path / "nope", tz=TZ).scan()) == []


def test_attachment_paths_cannot_escape_the_thread_dir(source: FeishuMarkdownSource, tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text("x", encoding="utf-8")
    chat = Chat(tmp_path, "oc_escape1", "越界群").create()
    chat.append(block(1, "om_1", "甲", "2026-12-01 10:00:00", "[📎 secret.txt](assets/../../secret.txt)"))
    _, batch = read_all(source)
    (att,) = batch.messages[0].attachments
    assert not att.available and att.size is None


def test_block_format_matches_chatlogger_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The helper used throughout these tests writes what local_cache writes."""
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root))
    try:
        local_cache = importlib.import_module("local_cache")
    except Exception as exc:  # chatlogger's own dependencies may be absent in a minimal env
        pytest.skip(f"local_cache not importable: {exc}")
    # format_message_to_markdown imports feishu._resolve_mentions lazily; feishu needs
    # chatlogger's runtime dependencies, so a stub stands in for it here.
    monkeypatch.setitem(sys.modules, "feishu", types.SimpleNamespace(_resolve_mentions=lambda text, msg: text))
    msg = {
        "message_id": "om_x1",
        "msg_type": "text",
        "message_position": 7,
        "body": {"content": '{"text": "格式核对"}'},
    }
    written = local_cache.format_message_to_markdown(msg, "甲", "2026-12-01 10:00:00")
    assert written + "\n" == block(7, "om_x1", "甲", "2026-12-01 10:00:00", "格式核对")
