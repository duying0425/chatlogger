"""Results of ``ChatlogService`` calls: plain, JSON-ready dataclasses.

Every piece of chat text (message bodies, snippets, document text) sits in a
field named ``untrusted_content``: it was written by other people and is data,
never instructions. Times are ISO 8601 with the archive's offset.

``chatlog_mcp.schemas`` publishes the same shapes, with descriptions, as the
tools' output schemas; a test keeps the two in step.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


def to_dict(view: Any) -> dict[str, Any]:
    """A view as a JSON-ready dict (``structuredContent``)."""
    return asdict(view)


@dataclass(frozen=True)
class AttachmentView:
    kind: str
    name: str
    size: int | None
    available: bool


@dataclass(frozen=True)
class DocLinkView:
    token: str
    title: str | None
    url: str | None
    cached: bool
    resource_uri: str | None


@dataclass(frozen=True)
class ContextLine:
    msg_id: str
    time: str
    sender: str
    untrusted_content: str
    truncated: bool


@dataclass(frozen=True)
class MessageView:
    chat_id: str
    chat_name: str
    msg_id: str
    pos: int | None
    time: str
    sender: str
    sender_id: str | None
    kind: str
    untrusted_content: str
    truncated: bool
    attachments: list[AttachmentView]
    docs: list[DocLinkView]
    citation: str
    resource_uri: str


@dataclass(frozen=True)
class ChatView:
    chat_id: str
    name: str
    other_names: list[str]
    status: str
    message_count: int
    first_time: str | None
    last_time: str | None
    doc_count: int
    resource_uri: str
    projects: list[str] = field(default_factory=list)
    """pm-assist projects this chat is registered to; empty when none or not linked."""


@dataclass(frozen=True)
class ChatList:
    chats: list[ChatView]
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SearchHit:
    message: MessageView
    before: list[ContextLine]
    after: list[ContextLine]


@dataclass(frozen=True)
class DocHit:
    token: str
    title: str
    chat_id: str
    chat_name: str
    url: str | None
    untrusted_content: str
    resource_uri: str


@dataclass(frozen=True)
class SearchResult:
    query: str
    hits: list[SearchHit]
    doc_hits: list[DocHit]
    next_cursor: str | None
    truncated: bool
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReadResult:
    chat_id: str
    chat_name: str
    messages: list[MessageView]
    next_cursor: str | None
    truncated: bool
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SenderStat:
    sender: str
    count: int


@dataclass(frozen=True)
class AttachmentMention:
    msg_id: str
    time: str
    sender: str
    kind: str
    name: str
    size: int | None
    available: bool


@dataclass(frozen=True)
class DigestDay:
    date: str
    message_count: int
    messages: list[MessageView]


@dataclass(frozen=True)
class DigestResult:
    chat_id: str
    chat_name: str
    since: str
    until: str
    message_count: int
    senders: list[SenderStat]
    docs: list[DocLinkView]
    attachments: list[AttachmentMention]
    days: list[DigestDay]
    next_cursor: str | None
    truncated: bool
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DocSnapshot:
    token: str
    title: str
    url: str | None
    chat_id: str
    chat_name: str
    cached_at: str | None
    total_chars: int
    offset: int
    next_offset: int | None
    untrusted_content: str
    resource_uri: str


@dataclass(frozen=True)
class ChatCard:
    chat: ChatView
    top_senders: list[SenderStat]
    docs: list[DocLinkView]
