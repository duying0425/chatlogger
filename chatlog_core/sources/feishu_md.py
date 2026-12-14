"""``FeishuMarkdownSource``: reads chatlogger's local Markdown cache.

Layout written by chatlogger's ``local_cache.py``::

    cache/{群名}_{chat_id}/{群名}.md          # header, then one block per message
    cache/{群名}_{chat_id}/assets/...         # images and files
    cache/{群名}_{chat_id}/assets/docs/{标题}_{doc_token}.md   # cloud-doc snapshots

A message block::

    <!-- msg_pos:134 msg_id:om_xxx -->        (missing when the position was 0)
    **张三** &nbsp; `2026-11-17 16:30:12`     (or: *系统消息 · 2026-11-17 16:30:12*)

    正文……

    ---

Incremental reading: the cursor records how many bytes were indexed and the
SHA-256 of that prefix. If the file still starts with the same bytes, only
the bytes after the offset are parsed; otherwise (speaker names healed, group
renamed, file replaced) the whole thread is re-read and the store replaces it.
Only complete blocks are consumed: a block being written at the end of the
file is left for the next run.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from chatlog_core.model import (
    CHANNEL_FEISHU,
    KIND_AUDIO,
    KIND_FILE,
    KIND_IMAGE,
    KIND_OTHER,
    KIND_SYSTEM,
    KIND_TEXT,
    KIND_VIDEO,
    MESSAGE_KINDS,
    Attachment,
    ChatMessage,
    ChatThread,
    DocInfo,
    DocRef,
    ThreadKey,
)
from chatlog_core.sources.base import ReadBatch, SourceThread
from chatlog_core.text import markdown_to_text, strip_comments, to_ms

log = logging.getLogger(__name__)

CURSOR_VERSION = 1

_META = re.compile(r"^<!--\s*msg_pos:(?P<pos>\d+)\s+msg_id:(?P<mid>\S+?)(?P<extra>(?:\s+[A-Za-z_]+:\S+)*)\s*-->\s*$")
_EXTRA = re.compile(r"([A-Za-z_]+):(\S+)")
_HEADER = re.compile(r"^\*\*(?P<speaker>.+?)\*\*\s*&nbsp;\s*`(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)`\s*$")
_SYSTEM = re.compile(r"^\*系统消息 · (?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)\*\s*$")
_SEPARATOR = "---"
_DIR_CHAT_ID = re.compile(r"(?:^|_)(oc_[0-9A-Za-z]+)$")
_HEAD_CHAT_ID = re.compile(r"^> - \*\*群聊 ID\*\*: `([^`]+)`", re.M)
_HEAD_NAME = re.compile(r"^> - \*\*群聊名称\*\*:\s*(.+?)\s*$", re.M)
_HEAD_TITLE = re.compile(r"^#\s+(.+?)\s+-\s+聊天记录归档\s*$", re.M)

_IMAGE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
_FILE = re.compile(r"\[📎 ([^\]]+?)\]\(([^)\s]+)\)")
_FILE_MISSING = re.compile(r"\[📎 ([^\]]+?) \(未下载或超出限制\)\]")
_MEDIA = re.compile(r"\[🎬 ([^\]]+?)\]\(([^)\s]+)\)")
_MEDIA_MISSING = re.compile(r"\[视频: ([^\]]+)\]")
_CACHED_DOC = re.compile(r"\[📄缓存\]\((assets/docs/[^)]+?\.md)\)")
_DOC_URL = re.compile(
    r"https?://[A-Za-z0-9.-]*(?:feishu\.cn|larksuite\.com|larkoffice\.com)/"
    r"(?:docx|wiki|docs|sheets|base|mindnotes|file)/([A-Za-z0-9]{8,})[^\s)\]>\"'，。；）]*"
)
_ONLY_IMAGE = re.compile(r"^!\[[^\]]*\]\([^)]*\)$")
_SKIP_NOTE = re.compile(r"^> ⚠️ \*.*\*\s*$", re.M)
"""chatlogger's note about skipped attachments; ignored when inferring the kind."""
_ONLY_FILE = re.compile(r"^\[📎 [^\]]+\](?:\([^)]*\))?$")


@dataclass(slots=True)
class _Line:
    start: int
    end: int
    text: str
    newline: bool


@dataclass(slots=True)
class _Block:
    lines: list[_Line] = field(default_factory=list)
    complete: bool = False

    @property
    def start(self) -> int:
        return self.lines[0].start

    @property
    def end(self) -> int:
        return self.lines[-1].end


def _lines(data: bytes, offset: int) -> list[_Line]:
    """Split ``data[offset:]`` into lines with byte positions (``\\r`` dropped from text)."""
    out: list[_Line] = []
    pos = offset
    size = len(data)
    while pos < size:
        nl = data.find(b"\n", pos)
        end = size if nl < 0 else nl + 1
        raw = data[pos:end]
        out.append(_Line(pos, end, raw.decode("utf-8", errors="replace").rstrip("\r\n"), nl >= 0))
        pos = end
    return out


def _is_header(text: str) -> bool:
    return bool(_HEADER.match(text) or _SYSTEM.match(text))


def _split(lines: list[_Line], *, at_boundary: bool) -> tuple[list[_Line], list[_Block]]:
    """Split lines into a preamble and message blocks.

    A block starts at a ``msg_pos`` comment. A block without one (old
    messages whose position was 0) starts at a speaker or system line that
    follows the writer's exact separator (a blank line, ``---``, a blank line)
    or opens the region when ``at_boundary``. A ``---`` inside a message (code,
    quoted logs) is therefore never taken for a separator. Every block but the
    last is complete; the last is complete when it ends with the separator.
    """
    preamble: list[_Line] = []
    blocks: list[_Block] = []
    history: list[str] = []  # stripped text of the lines before the current one
    region_open = at_boundary  # still at the start of the region (only blank lines so far)
    for line in lines:
        text = line.text
        stripped = text.strip()
        starts = False
        if _META.match(text):
            starts = True
        elif _is_header(text) and not (history and _META.match(history[-1])):
            after_separator = len(history) >= 3 and history[-1] == "" and history[-2] == _SEPARATOR and history[-3] == ""
            starts = region_open or after_separator
        if starts:
            blocks.append(_Block([line]))
        elif blocks:
            blocks[-1].lines.append(line)
        else:
            preamble.append(line)
        if stripped:
            region_open = False
        history.append(stripped)
        if len(history) > 3:
            history.pop(0)
    for block in blocks[:-1]:
        block.complete = True
    if blocks:
        last = blocks[-1]
        meaningful = [ln for ln in last.lines if ln.text.strip()]
        last.complete = (
            len(meaningful) > 1 and meaningful[-1].text.strip() == _SEPARATOR and meaningful[-1].newline
        )
    return preamble, blocks


def _body_lines(lines: list[str]) -> list[str]:
    """Trim blank lines and the trailing ``---`` separator."""
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip() == _SEPARATOR:
        lines.pop()
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    return lines


def _attachments(body: str, thread_dir: Path) -> tuple[Attachment, ...]:
    found: list[Attachment] = []

    def local(kind: str, name: str, ref: str) -> Attachment:
        if not ref.startswith("assets/"):
            return Attachment(kind, name, None, None, False)
        size = _safe_size(thread_dir, ref)
        return Attachment(kind, name, ref, size, size is not None)

    for match in _IMAGE.finditer(body):
        ref = match.group(1)
        found.append(local(KIND_IMAGE, os.path.basename(ref) if ref.startswith("assets/") else "图片", ref))
    for match in _FILE.finditer(body):
        found.append(local(KIND_FILE, match.group(1), match.group(2)))
    for match in _FILE_MISSING.finditer(body):
        found.append(Attachment(KIND_FILE, match.group(1), None, None, False))
    for match in _MEDIA.finditer(body):
        found.append(local(KIND_VIDEO, match.group(1), match.group(2)))
    for match in _MEDIA_MISSING.finditer(body):
        found.append(Attachment(KIND_VIDEO, match.group(1), None, None, False))
    return tuple(found)


def _safe_size(root: Path, ref: str) -> int | None:
    """Size of ``root/ref`` if it is a file inside ``root``; never follows paths outside it."""
    try:
        target = (root / ref).resolve()
        if not target.is_relative_to(root.resolve()):
            return None
        return target.stat().st_size if target.is_file() else None
    except OSError:
        return None


def _doc_refs(body: str) -> tuple[DocRef, ...]:
    refs: dict[str, DocRef] = {}
    for match in _DOC_URL.finditer(body):
        token = match.group(1)
        refs.setdefault(token, DocRef(token=token, url=match.group(0)))
    for match in _CACHED_DOC.finditer(body):
        ref = match.group(1)
        title, token = _split_doc_name(os.path.basename(ref))
        if not token:
            continue
        old = refs.get(token)
        refs[token] = DocRef(token=token, url=old.url if old else None, title=title or None, snapshot_ref=ref)
    return tuple(refs.values())


def _split_doc_name(filename: str) -> tuple[str, str]:
    """``{title}_{token}.md`` → ``(title, token)``; token has no underscore."""
    stem = filename[:-3] if filename.endswith(".md") else filename
    title, sep, token = stem.rpartition("_")
    if not sep or not re.fullmatch(r"[A-Za-z0-9]{6,}", token):
        return stem, ""
    return title, token


def _kind(body: str, system: bool, declared: str | None) -> str:
    if declared and declared in MESSAGE_KINDS:
        return declared
    if system:
        return KIND_SYSTEM
    stripped = _SKIP_NOTE.sub("", body).strip()
    if _ONLY_IMAGE.match(stripped):
        return KIND_IMAGE
    if _ONLY_FILE.match(stripped):
        return KIND_FILE
    if stripped == "[🎵 语音消息]":
        return KIND_AUDIO
    if stripped == "[🎬 视频消息]" or _MEDIA.fullmatch(stripped):
        return KIND_VIDEO
    return KIND_TEXT if stripped else KIND_OTHER


class FeishuMarkdownSource:
    """Reads ``cache/*_{oc_id}/*.md`` written by chatlogger. Implements ``ChatSource``."""

    name = "feishu-md"

    def __init__(self, cache_dir: Path, *, tz: tzinfo) -> None:
        self.cache_dir = Path(cache_dir).resolve()
        self.tz = tz

    # ----- discovery -----

    def scan(self) -> Iterable[SourceThread]:
        """One ``SourceThread`` per chat directory that has a Markdown archive."""
        if not self.cache_dir.is_dir():
            log.warning("cache directory %s does not exist", self.cache_dir)
            return []
        found: dict[ThreadKey, tuple[int, SourceThread]] = {}
        for entry in sorted(os.scandir(self.cache_dir), key=lambda e: e.name):
            if not entry.is_dir(follow_symlinks=False):
                continue
            described = self._describe(Path(entry.path))
            if described is None:
                continue
            item, md_mtime = described
            previous = found.get(item.thread.key)
            if previous is not None:
                log.warning(
                    "two archives for %s: %s and %s; using the newer one",
                    item.thread.key, previous[1].locator, item.locator,
                )
                if previous[0] >= md_mtime:
                    continue
            found[item.thread.key] = (md_mtime, item)
        return [item for _, item in found.values()]

    def _describe(self, thread_dir: Path) -> tuple[SourceThread, int] | None:
        md = self._markdown_file(thread_dir)
        if md is None:
            return None
        head = self._head(md)
        chat_id = _first(_HEAD_CHAT_ID, head) or _first(_DIR_CHAT_ID, thread_dir.name)
        if not chat_id:
            log.warning("skip %s: no chat id in header or directory name", thread_dir.name)
            return None
        name = _first(_HEAD_NAME, head) or _first(_HEAD_TITLE, head) or _DIR_CHAT_ID.sub("", thread_dir.name)
        st = md.stat()
        docs_count, docs_size, docs_mtime = self._docs_signature(thread_dir)
        rel_md = self._rel(md)
        fingerprint = f"{rel_md}|{st.st_size}|{st.st_mtime_ns}|{docs_count}|{docs_size}|{docs_mtime}"
        thread = ChatThread(ThreadKey(CHANNEL_FEISHU, chat_id), name=name or chat_id, source_ref=rel_md)
        return SourceThread(thread=thread, fingerprint=fingerprint, locator=thread_dir.name), st.st_mtime_ns

    @staticmethod
    def _markdown_file(thread_dir: Path) -> Path | None:
        candidates = sorted(p for p in thread_dir.glob("*.md") if p.is_file())
        if not candidates:
            return None
        if len(candidates) > 1:  # chatlogger keeps one; prefer the largest if several exist
            candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
        return candidates[0]

    @staticmethod
    def _head(md: Path) -> str:
        with md.open("rb") as handle:
            return handle.read(4096).decode("utf-8", errors="replace")

    @staticmethod
    def _docs_dir(thread_dir: Path) -> Path:
        return thread_dir / "assets" / "docs"

    def _docs_signature(self, thread_dir: Path) -> tuple[int, int, int]:
        count = size = newest = 0
        for doc in self._doc_files(thread_dir):
            st = doc.stat()
            count += 1
            size += st.st_size
            newest = max(newest, st.st_mtime_ns)
        return count, size, newest

    def _doc_files(self, thread_dir: Path) -> Iterator[Path]:
        docs_dir = self._docs_dir(thread_dir)
        if not docs_dir.is_dir():
            return iter(())
        return (p for p in sorted(docs_dir.glob("*.md")) if p.is_file())

    def _rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.cache_dir).as_posix()

    def _thread_dir(self, item: SourceThread) -> Path:
        path = (self.cache_dir / item.locator).resolve()
        if not path.is_relative_to(self.cache_dir) or not path.is_dir():
            raise FileNotFoundError(f"thread directory not found: {item.locator}")
        return path

    # ----- reading -----

    def read(self, item: SourceThread, cursor: Mapping[str, Any] | None) -> ReadBatch:
        """Read new complete blocks since ``cursor``, or the whole thread when it was rewritten."""
        thread_dir = self._thread_dir(item)
        md = self._markdown_file(thread_dir)
        if md is None:
            raise FileNotFoundError(f"no Markdown archive in {item.locator}")
        data = md.read_bytes()
        rel_md = self._rel(md)
        notes: list[str] = []
        offset, ordinal = self._resume_point(cursor, rel_md, data)
        reset = offset == 0
        preamble, blocks = _split(_lines(data, offset), at_boundary=offset > 0)
        if offset and any(line.text.strip() for line in preamble):
            notes.append("text appended inside an indexed message; re-reading the thread")
            offset, ordinal, reset = 0, 0, True
            preamble, blocks = _split(_lines(data, 0), at_boundary=False)
        complete = [b for b in blocks if b.complete]
        if blocks and not blocks[-1].complete:
            notes.append("last message is still being written; left for the next run")
        messages = self._messages(item.thread.key, complete, ordinal, thread_dir, notes)
        finished = not blocks or blocks[-1].complete
        if reset and not finished:
            # The file may be mid-rewrite: read it in full again next time, so the
            # store can drop messages the rewrite removed once it sees the whole file.
            new_offset, read_blocks = 0, 0
        elif complete:
            new_offset, read_blocks = complete[-1].end, ordinal + len(complete)
        elif reset:
            new_offset, read_blocks = self._header_end(preamble), 0
        else:
            new_offset, read_blocks = offset, ordinal
        new_cursor = {
            "v": CURSOR_VERSION,
            "path": rel_md,
            "offset": new_offset,
            "sha256": hashlib.sha256(data[:new_offset]).hexdigest(),
            "blocks": read_blocks,
        }
        thread = ChatThread(item.thread.key, self._thread_name(data, item), item.thread.kind, rel_md)
        return ReadBatch(
            thread=thread,
            messages=messages,
            cursor=new_cursor,
            reset=reset,
            docs=self._docs(thread_dir),
            notes=notes,
            complete=finished,
        )

    @staticmethod
    def _resume_point(cursor: Mapping[str, Any] | None, rel_md: str, data: bytes) -> tuple[int, int]:
        """``(offset, ordinal)`` to continue from, or ``(0, 0)`` to re-read everything."""
        if not cursor or cursor.get("v") != CURSOR_VERSION or cursor.get("path") != rel_md:
            return 0, 0
        offset = cursor.get("offset")
        blocks = cursor.get("blocks")
        if not isinstance(offset, int) or not isinstance(blocks, int) or offset <= 0 or offset > len(data):
            return 0, 0
        if hashlib.sha256(data[:offset]).hexdigest() != cursor.get("sha256"):
            return 0, 0
        return offset, blocks

    @staticmethod
    def _header_end(preamble: list[_Line]) -> int:
        """End of the file header if it is complete (ends with ``---``), else 0."""
        meaningful = [line for line in preamble if line.text.strip()]
        if meaningful and meaningful[-1].text.strip() == _SEPARATOR:
            return preamble[-1].end
        return 0

    def _thread_name(self, data: bytes, item: SourceThread) -> str:
        head = data[:4096].decode("utf-8", errors="replace")
        return _first(_HEAD_NAME, head) or _first(_HEAD_TITLE, head) or item.thread.name

    def _messages(
        self, key: ThreadKey, blocks: list[_Block], first_ordinal: int, thread_dir: Path, notes: list[str]
    ) -> list[ChatMessage]:
        messages: list[ChatMessage] = []
        seen_ids: dict[str, int] = {}
        last_ts = 0
        unparsed = 0
        for index, block in enumerate(blocks):
            message = self._message(key, block, first_ordinal + index, thread_dir, last_ts)
            if message is None:
                unparsed += 1
                continue
            if message.msg_id in seen_ids:  # identical fallback ids (same time and text)
                seen_ids[message.msg_id] += 1
                message = _with_id(message, f"{message.msg_id}-{seen_ids[message.msg_id]}")
            else:
                seen_ids[message.msg_id] = 1
            last_ts = message.ts
            messages.append(message)
        if unparsed:
            notes.append(f"{unparsed} block(s) without a readable speaker/time line were kept with the previous time")
        return messages

    def _message(
        self, key: ThreadKey, block: _Block, ordinal: int, thread_dir: Path, last_ts: int
    ) -> ChatMessage | None:
        lines = [line.text for line in block.lines]
        meta = _META.match(lines[0])
        extra: dict[str, str] = {}
        pos = 0
        msg_id = ""
        if meta:
            pos = int(meta.group("pos"))
            msg_id = meta.group("mid")
            extra = dict(_EXTRA.findall(meta.group("extra") or ""))
            lines = lines[1:]
        while lines and not lines[0].strip():
            lines.pop(0)
        speaker = ""
        system = False
        ts = last_ts
        header_found = False
        if lines:
            header = _HEADER.match(lines[0])
            sys_header = _SYSTEM.match(lines[0]) if not header else None
            if header or sys_header:
                header_found = True
                match = header or sys_header
                assert match is not None
                ts = self._parse_ts(match.group("ts"), last_ts)
                if header:
                    speaker = header.group("speaker").strip()
                else:
                    speaker, system = "系统", True
                lines = lines[1:]
        if not header_found and not meta:
            return None
        body_md = strip_comments("\n".join(_body_lines(lines))).strip()
        if not msg_id:
            digest = hashlib.sha1(f"{ts}|{body_md}".encode()).hexdigest()[:16]
            msg_id = f"h_{digest}"
        sender_id = extra.get("sender_id")
        if not sender_id and speaker.startswith("ou_") and re.fullmatch(r"ou_[0-9a-fA-F]+", speaker):
            sender_id = speaker
        return ChatMessage(
            thread=key,
            msg_id=msg_id,
            ts=ts,
            sender_name=speaker,
            text_md=body_md,
            text=markdown_to_text(body_md),
            kind=_kind(body_md, system, extra.get("type")),
            seq=pos or None,
            sender_id=sender_id,
            ordinal=ordinal,
            attachments=_attachments(body_md, thread_dir),
            doc_refs=_doc_refs(body_md),
        )

    def _parse_ts(self, value: str, fallback: int) -> int:
        fmt = "%Y-%m-%d %H:%M:%S" if value.count(":") == 2 else "%Y-%m-%d %H:%M"
        try:
            return to_ms(datetime.strptime(value, fmt).replace(tzinfo=self.tz))
        except ValueError:
            return fallback

    # ----- documents -----

    def _docs(self, thread_dir: Path) -> list[DocInfo]:
        docs: dict[str, DocInfo] = {}
        for path in self._doc_files(thread_dir):
            title, token = _split_doc_name(path.name)
            if not token:
                continue
            st = path.stat()
            info = DocInfo(
                token=token,
                title=title,
                ref=path.relative_to(thread_dir).as_posix(),
                size=st.st_size,
                mtime=st.st_mtime_ns // 1_000_000,
            )
            if token not in docs or docs[token].mtime < info.mtime:
                docs[token] = info
        return list(docs.values())

    def load_doc(self, item: SourceThread, doc: DocInfo) -> str:
        """Text of a snapshot; the path must stay inside the thread directory."""
        thread_dir = self._thread_dir(item)
        path = (thread_dir / doc.ref).resolve()
        if not path.is_relative_to(thread_dir):
            raise PermissionError(f"document path escapes the thread directory: {doc.ref}")
        return path.read_text(encoding="utf-8", errors="replace")


def _first(pattern: re.Pattern[str], text: str) -> str | None:
    match = pattern.search(text)
    return match.group(1).strip() if match else None


def _with_id(message: ChatMessage, msg_id: str) -> ChatMessage:
    return replace(message, msg_id=msg_id)
