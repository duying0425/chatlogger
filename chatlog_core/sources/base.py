"""The ``ChatSource`` protocol: how an archive is read into ``ChatMessage``.

A source owns everything about its storage format, including how it resumes:
the indexer hands back the opaque ``cursor`` the source returned last time and
never interprets it. A source decides on its own whether a change can be read
incrementally or the thread must be re-read in full (``ReadBatch.reset``).

New archives (WeChat uploads, Feishu event logs, ``pm-chat/1`` batches) are
added as new sources; the store, access and protocol layers do not change.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from chatlog_core.model import ChatMessage, ChatThread, DocInfo


@dataclass(frozen=True, slots=True)
class SourceThread:
    """A thread found by ``ChatSource.scan``.

    ``fingerprint`` is a cheap change token (sizes and modification times):
    when it equals the fingerprint stored at the last successful read, the
    indexer skips the thread without reading it.
    """

    thread: ChatThread
    fingerprint: str
    locator: str
    """Source-specific handle passed back to ``read``/``load_doc`` (for files: a relative path)."""


@dataclass(slots=True)
class ReadBatch:
    """What one ``ChatSource.read`` call produced.

    When ``reset`` is true, ``messages`` is the complete content of the thread
    and the store replaces what it holds (messages no longer present are
    removed). Otherwise ``messages`` are new or changed messages to upsert.
    ``docs`` lists every document snapshot the thread currently has.
    """

    thread: ChatThread
    messages: list[ChatMessage]
    cursor: dict[str, Any]
    reset: bool
    docs: list[DocInfo] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    complete: bool = True
    """False when the source left a partly written message for later; the thread is read again next run."""


@runtime_checkable
class ChatSource(Protocol):
    """An archive of chats that can be scanned and read incrementally."""

    name: str
    """Adapter id stored with each thread, for example ``feishu-md``."""

    def scan(self) -> Iterable[SourceThread]:
        """List the threads currently in the archive, without reading messages."""
        ...

    def read(self, item: SourceThread, cursor: Mapping[str, Any] | None) -> ReadBatch:
        """Read new messages since ``cursor`` (``None``: read everything)."""
        ...

    def load_doc(self, item: SourceThread, doc: DocInfo) -> str:
        """Return the Markdown text of one document snapshot."""
        ...
