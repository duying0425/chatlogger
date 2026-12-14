"""The ``MessageStore`` protocol: the derived, rebuildable message index.

Every read method takes a ``ThreadScope``. The scope is applied inside the
query (never by filtering results afterwards), so a caller can only ever see
rows of the threads its scope names. ``ThreadScope.everything()`` exists for
operator tools (the indexer CLI); request handlers always build a scope from
an ``AccessPolicy``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from chatlog_core.model import StoredDoc, StoredMessage, ThreadInfo, ThreadKey
from chatlog_core.sources.base import ReadBatch


@dataclass(frozen=True, slots=True)
class ThreadScope:
    """The set of threads a query may read.

    ``keys`` is ``None`` only for ``everything()``. Dissolved threads are left
    out unless ``include_dissolved`` is set.
    """

    keys: frozenset[ThreadKey] | None
    include_dissolved: bool = False

    @classmethod
    def only(cls, keys: Iterable[ThreadKey], *, include_dissolved: bool = False) -> ThreadScope:
        """A scope limited to ``keys`` (possibly empty: sees nothing)."""
        return cls(frozenset(keys), include_dissolved)

    @classmethod
    def everything(cls, *, include_dissolved: bool = True) -> ThreadScope:
        """Every indexed thread. For operator tools only, never for request handlers."""
        return cls(None, include_dissolved)

    def narrowed(self, keys: Iterable[ThreadKey]) -> ThreadScope:
        """This scope intersected with ``keys``."""
        wanted = frozenset(keys)
        return ThreadScope(wanted if self.keys is None else self.keys & wanted, self.include_dissolved)

    @property
    def is_empty(self) -> bool:
        return self.keys is not None and not self.keys


@dataclass(frozen=True, slots=True)
class Position:
    """Sort key of a message in time order: ``(ts, ordinal, row_id)``."""

    ts: int
    ordinal: int
    row_id: int

    @classmethod
    def of(cls, message: StoredMessage) -> Position:
        """The position of ``message``: paging ``after`` it starts with the next one."""
        return cls(message.ts, message.ordinal, message.row_id)

    @classmethod
    def before(cls, message: StoredMessage) -> Position:
        """A position just before ``message``: paging forward ``after`` it starts with ``message``."""
        return cls(message.ts, message.ordinal, message.row_id - 1)


@dataclass(frozen=True, slots=True)
class MessageFilter:
    """Common message filters. Times are epoch ms: ``since`` inclusive, ``until`` exclusive."""

    since: int | None = None
    until: int | None = None
    sender: str | None = None
    """Substring of the sender name, or an exact sender id."""
    kinds: frozenset[str] | None = None
    thread: ThreadKey | None = None
    """Limit to one thread (still subject to the scope)."""


@dataclass(frozen=True, slots=True)
class ThreadState:
    """What the store remembers about the last read of a thread."""

    source: str
    fingerprint: str
    cursor: Mapping[str, Any]


@dataclass(slots=True)
class ApplyResult:
    """Outcome of ``MessageStore.apply``."""

    applied: bool
    added: int = 0
    updated: int = 0
    removed: int = 0
    docs_changed: int = 0
    docs_removed: int = 0


@dataclass(frozen=True, slots=True)
class SenderCount:
    name: str
    count: int


@dataclass(slots=True)
class StoreStats:
    threads: int = 0
    messages: int = 0
    docs: int = 0
    by_thread: list[tuple[ThreadInfo, int]] = field(default_factory=list)


@runtime_checkable
class MessageStore(Protocol):
    """Derived message index: idempotent writes, scoped reads."""

    min_fts_chars: int
    """Shortest search term the full-text index can match; shorter terms fall back to a scan."""

    # ----- write side (indexer) -----

    def thread_state(self, key: ThreadKey) -> ThreadState | None:
        """Fingerprint and cursor stored at the last successful read, if any."""
        ...

    def apply(
        self,
        batch: ReadBatch,
        *,
        source: str,
        fingerprint: str,
        doc_texts: Mapping[str, str],
        expected_cursor: Mapping[str, Any] | None,
    ) -> ApplyResult:
        """Write one batch atomically.

        Upserts messages by ``(thread, msg_id)``; when ``batch.reset`` is set,
        removes the thread's messages that the batch does not contain. Docs in
        ``batch.docs`` are kept, those missing are removed, and ``doc_texts``
        supplies the text of new or changed ones. If the stored cursor is no
        longer ``expected_cursor`` (another indexer got there first) nothing is
        written and ``applied`` is false.
        """
        ...

    def doc_versions(self, key: ThreadKey) -> dict[str, str]:
        """``{token: DocInfo.version}`` of the snapshots stored for a thread."""
        ...

    def set_thread_meta(self, key: ThreadKey, *, alt_names: Iterable[str], status: str) -> None:
        """Record names and status known from outside the archive (chatlogger's settings)."""
        ...

    def remove_thread(self, key: ThreadKey) -> None:
        """Drop a thread and everything indexed for it."""
        ...

    def thread_keys(self) -> set[ThreadKey]:
        """Keys of all indexed threads, regardless of status."""
        ...

    # ----- read side (always scoped) -----

    def list_threads(
        self,
        scope: ThreadScope,
        *,
        name_query: str | None = None,
        active_since: int | None = None,
        limit: int | None = None,
    ) -> list[ThreadInfo]:
        """Threads in scope, most recently active first."""
        ...

    def get_thread(self, scope: ThreadScope, key: ThreadKey) -> ThreadInfo | None:
        ...

    def search(
        self,
        scope: ThreadScope,
        terms: tuple[str, ...],
        flt: MessageFilter,
        *,
        limit: int,
        after: Position | None = None,
        newest_first: bool = True,
    ) -> list[StoredMessage]:
        """Messages containing every term (in the text or the sender name).

        Terms of at least ``min_fts_chars`` characters use the full-text index;
        shorter ones use a substring scan. ``after`` continues a previous page.
        """
        ...

    def messages(
        self,
        scope: ThreadScope,
        flt: MessageFilter,
        *,
        limit: int,
        after: Position | None = None,
        newest_first: bool = False,
    ) -> list[StoredMessage]:
        """Messages in time order, after ``after`` when given (keyset paging)."""
        ...

    def seek_seq(self, scope: ThreadScope, key: ThreadKey, seq: int) -> StoredMessage | None:
        """The first message of a thread whose position (``seq``) is at least ``seq``."""
        ...

    def message(self, scope: ThreadScope, key: ThreadKey, msg_id: str) -> StoredMessage | None:
        ...

    def neighbors(
        self, scope: ThreadScope, message: StoredMessage, *, before: int, after: int
    ) -> tuple[list[StoredMessage], list[StoredMessage]]:
        """Up to ``before`` earlier and ``after`` later messages of the same thread, in time order."""
        ...

    def sender_counts(self, scope: ThreadScope, flt: MessageFilter, *, limit: int) -> list[SenderCount]:
        """Message counts per sender, largest first."""
        ...

    def docs(self, scope: ThreadScope, key: ThreadKey) -> list[StoredDoc]:
        """Document snapshots of one thread (text omitted: ``text_md`` is empty)."""
        ...

    def get_doc(self, scope: ThreadScope, token: str) -> StoredDoc | None:
        """One document snapshot by token, from any thread in scope."""
        ...

    def search_docs(self, scope: ThreadScope, terms: tuple[str, ...], *, limit: int) -> list[StoredDoc]:
        """Document snapshots whose title or text contains every term."""
        ...

    def stats(self) -> StoreStats:
        ...
