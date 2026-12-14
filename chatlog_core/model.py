"""Data types shared by every layer.

Field names follow pm-assist's ``pm-chat/1`` upload format and the message
table in 《聊天记录接入》 6.1 (thread id, source channel, msg_id, seq, sender
name and optional sender id, time, text, kind, attachments), so this index can
later become the authoritative message table or feed pm-assist directly.

All timestamps are Unix epoch milliseconds (UTC). Rendering into a local time
zone happens at the edges (sources parse it, views format it).
"""

from __future__ import annotations

from dataclasses import dataclass, field

CHANNEL_FEISHU = "feishu"
"""Channel name for Feishu (Lark) chats."""

# Message kinds. ``text`` covers Feishu text and rich-text (post) messages.
KIND_TEXT = "text"
KIND_IMAGE = "image"
KIND_FILE = "file"
KIND_AUDIO = "audio"
KIND_VIDEO = "video"
KIND_SYSTEM = "system"
KIND_OTHER = "other"
MESSAGE_KINDS = frozenset({KIND_TEXT, KIND_IMAGE, KIND_FILE, KIND_AUDIO, KIND_VIDEO, KIND_SYSTEM, KIND_OTHER})

# Thread status. ``dissolved`` threads are hidden unless explicitly requested.
STATUS_NORMAL = "normal"
STATUS_DISSOLVED = "dissolved"
STATUS_EXITED = "exited"


@dataclass(frozen=True, slots=True)
class ThreadKey:
    """Identity of a conversation across channels: ``(channel, external_id)``."""

    channel: str
    external_id: str

    def __str__(self) -> str:
        return f"{self.channel}:{self.external_id}"

    @classmethod
    def parse(cls, value: str) -> ThreadKey:
        """Parse ``"channel:external_id"`` (the external id may itself contain ``:``)."""
        channel, sep, external_id = value.partition(":")
        if not sep or not channel or not external_id:
            raise ValueError(f"not a thread key: {value!r}")
        return cls(channel, external_id)


@dataclass(frozen=True, slots=True)
class Attachment:
    """A file, image or media item attached to a message.

    ``ref`` is the path relative to the thread's archive directory (for example
    ``assets/a.png``), or ``None`` when the archive did not keep the file.
    Contents are never served; only name, size and availability are.
    """

    kind: str
    name: str
    ref: str | None = None
    size: int | None = None
    available: bool = False


@dataclass(frozen=True, slots=True)
class DocRef:
    """A cloud document mentioned in a message, with its local snapshot if any."""

    token: str
    url: str | None = None
    title: str | None = None
    snapshot_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ChatThread:
    """One conversation as its source describes it."""

    key: ThreadKey
    name: str
    kind: str = "group"
    source_ref: str = ""
    """Where the source keeps it (for the Markdown cache: path relative to the cache root)."""


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """One message, normalized from any source.

    ``msg_id`` is unique within its thread. ``seq`` is the collector-assigned
    position (Feishu ``message_position``); it may be missing for old blocks.
    ``ordinal`` is the position within the source and breaks ties between
    messages sent in the same millisecond.
    """

    thread: ThreadKey
    msg_id: str
    ts: int
    sender_name: str
    text_md: str
    text: str
    kind: str = KIND_TEXT
    seq: int | None = None
    sender_id: str | None = None
    ordinal: int = 0
    attachments: tuple[Attachment, ...] = ()
    doc_refs: tuple[DocRef, ...] = ()


@dataclass(frozen=True, slots=True)
class DocInfo:
    """A cached cloud-document snapshot as listed by a source (without its text)."""

    token: str
    title: str
    ref: str
    size: int
    mtime: int
    """Modification time of the snapshot file, epoch milliseconds."""

    @property
    def version(self) -> str:
        """Change token: a snapshot whose version changed must be re-read."""
        return f"{self.size}:{self.mtime}"


@dataclass(frozen=True, slots=True)
class ThreadInfo:
    """A thread as stored in the index, with statistics."""

    key: ThreadKey
    name: str
    alt_names: tuple[str, ...] = ()
    kind: str = "group"
    status: str = STATUS_NORMAL
    message_count: int = 0
    first_ts: int | None = None
    last_ts: int | None = None
    max_seq: int | None = None
    doc_count: int = 0
    indexed_at: str | None = None


@dataclass(frozen=True, slots=True)
class StoredMessage:
    """A message read back from the index."""

    row_id: int
    thread: ThreadKey
    msg_id: str
    ts: int
    sender_name: str
    text_md: str
    text: str
    kind: str
    seq: int | None
    sender_id: str | None
    ordinal: int
    attachments: tuple[Attachment, ...] = ()
    doc_refs: tuple[DocRef, ...] = ()
    version: int = 1


@dataclass(frozen=True, slots=True)
class StoredDoc:
    """A document snapshot read back from the index."""

    thread: ThreadKey
    token: str
    title: str
    ref: str
    mtime: int
    size: int
    text_md: str
    url: str | None = None


@dataclass(slots=True)
class IndexStats:
    """Counters reported by one indexing run."""

    threads_seen: int = 0
    threads_changed: int = 0
    threads_rebuilt: int = 0
    threads_removed: int = 0
    messages_added: int = 0
    messages_updated: int = 0
    messages_removed: int = 0
    docs_changed: int = 0
    docs_removed: int = 0
    seconds: float = 0.0
    notes: list[str] = field(default_factory=list)
