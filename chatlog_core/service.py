"""``ChatlogService``: the read-only use cases behind every tool and resource.

Each call runs the same pipeline: rate limit → the caller's visible scope
(``AccessPolicy``) → store queries restricted to that scope in SQL → result
views within a character budget → audit record. Transport layers (MCP, CLI)
only translate arguments and render results.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, TypeVar
from urllib.parse import quote

from chatlog_core.access import AccessPolicy, Principal
from chatlog_core.errors import (
    ChatlogError,
    InvalidRequest,
    NotVisible,
    RateLimited,
)
from chatlog_core.model import CHANNEL_FEISHU, MESSAGE_KINDS, ThreadInfo, ThreadKey
from chatlog_core.projects import ProjectNames
from chatlog_core.settings import Settings
from chatlog_core.state import AuditEntry, StateStore
from chatlog_core.store.base import MessageFilter, MessageStore, Position, StoredDoc, StoredMessage, ThreadScope
from chatlog_core.text import (
    TimeParseError,
    day_bounds,
    display_markdown,
    doc_token,
    format_ms,
    from_ms,
    iso_ms,
    parse_moment,
    search_terms,
    snippet,
    to_ms,
    truncate,
)
from chatlog_core.views import (
    AttachmentMention,
    AttachmentView,
    ChatCard,
    ChatList,
    ChatView,
    ContextLine,
    DigestDay,
    DigestResult,
    DocHit,
    DocLinkView,
    DocSnapshot,
    MessageView,
    ReadResult,
    SearchHit,
    SearchResult,
    SenderStat,
)

T = TypeVar("T")

CHANNEL_LABELS = {CHANNEL_FEISHU: "飞书"}
URI_SCHEME = "chatlog"
DEFAULT_WINDOW = 5
MAX_WINDOW = 50
DOC_HITS = 5
DIGEST_SCAN_LIMIT = 20_000

__all__ = [
    "ChatlogError", "InvalidRequest", "NotVisible", "RateLimited", "ChatlogService",
]


CHAT_NOT_VISIBLE = "找不到这个会话，或它没有对你开放。用 list_chats 查看你能读的会话。"


# ----- URIs -----


def chat_uri(chat_id: str) -> str:
    return f"{URI_SCHEME}://chats/{quote(chat_id, safe='')}"


def day_uri(chat_id: str, day: str) -> str:
    return f"{chat_uri(chat_id)}/days/{day}"


def message_uri(chat_id: str, msg_id: str) -> str:
    return f"{chat_uri(chat_id)}/messages/{quote(msg_id, safe='')}"


def doc_uri(token: str) -> str:
    return f"{URI_SCHEME}://docs/{quote(token, safe='')}"


# ----- helpers -----


class RateLimiter:
    """At most ``per_minute`` calls per subject in any 60-second window (0 = unlimited)."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_minute = per_minute
        self._clock = clock
        self._calls: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, subject: str) -> None:
        if self.per_minute <= 0:
            return
        now = self._clock()
        with self._lock:
            calls = self._calls.setdefault(subject, deque())
            while calls and now - calls[0] >= 60:
                calls.popleft()
            if len(calls) >= self.per_minute:
                wait = int(60 - (now - calls[0])) + 1
                raise RateLimited(f"调用太频繁：每分钟最多 {self.per_minute} 次，请约 {wait} 秒后再试。")
            calls.append(now)


def encode_cursor(kind: str, params: dict[str, Any], state: dict[str, Any]) -> str:
    """An opaque cursor bound to the query that produced it."""
    payload = {"v": 1, "k": kind, "h": _params_hash(params), "s": state}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str, kind: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
        ok = payload.get("v") == 1 and payload.get("k") == kind and isinstance(payload.get("s"), dict)
    except (ValueError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise InvalidRequest("cursor 无效：请原样传回上一次结果里的 next_cursor，或去掉 cursor 从头查。")
    if payload["h"] != _params_hash(params):
        raise InvalidRequest("cursor 与这次的查询条件不一致：翻页时其他参数要和上一次相同，或去掉 cursor 重新查。")
    return payload["s"]


def _params_hash(params: dict[str, Any]) -> str:
    raw = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _position_state(pos: Position) -> dict[str, int]:
    return {"ts": pos.ts, "o": pos.ordinal, "id": pos.row_id}


def _state_position(state: dict[str, Any]) -> Position:
    try:
        return Position(int(state["ts"]), int(state["o"]), int(state["id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidRequest("cursor 无效：请去掉 cursor 从头查。") from exc


def _unset(value: Any) -> bool:
    """Arguments left at their default, omitted from audit records (``0`` is a real value)."""
    return value is None or value is False or value == "" or value == [] or value == ()


def _clamp(value: int | None, default: int, maximum: int, minimum: int = 1) -> int:
    if value is None:
        return default
    return max(minimum, min(int(value), maximum))


@dataclass
class _Budget:
    """Characters of chat text still allowed in one result. The first item always fits."""

    left: int
    used_any: bool = False

    def take(self, chars: int) -> bool:
        if self.used_any and chars > self.left:
            return False
        self.left -= chars
        self.used_any = True
        return True


@dataclass
class _Call:
    """Bookkeeping for one audited call."""

    threads: set[str] = field(default_factory=set)
    count: int = 0


_FEISHU_CHAT_ID = re.compile(r"^oc_[0-9A-Za-z]+$")


class ChatlogService:
    """Read-only chat archive queries, scoped per caller."""

    def __init__(
        self,
        store: MessageStore,
        policy: AccessPolicy,
        state: StateStore | None,
        settings: Settings,
        *,
        clock: Callable[[], float] = time.time,
        project_names: ProjectNames | None = None,
    ) -> None:
        self.store = store
        self.policy = policy
        self.state = state
        self.settings = settings
        self.tz = settings.archive_tz
        self._clock = clock
        self._project_names = project_names
        self._limiter = RateLimiter(settings.rate_per_minute)

    # ----- plumbing -----

    def _run(self, principal: Principal, action: str, args: dict[str, Any], fn: Callable[[_Call], T]) -> T:
        started = time.monotonic()
        call = _Call()
        status = "ok"
        try:
            self._limiter.check(principal.subject)
            return fn(call)
        except ChatlogError as exc:
            status = exc.code
            raise
        except Exception:
            status = "error"
            raise
        finally:
            if self.state is not None:
                self.state.audit(
                    AuditEntry(
                        subject=principal.subject,
                        client=principal.client,
                        action=action,
                        args={k: v for k, v in args.items() if not _unset(v)},
                        threads=tuple(sorted(call.threads)),
                        result_count=call.count,
                        status=status,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                )

    def _scope(self, principal: Principal, *, include_dissolved: bool,
               project: str | None = None) -> ThreadScope:
        return self.policy.scope(principal, include_dissolved=include_dissolved, project=project)

    def _time(self, value: str | None, *, end: bool = False) -> int | None:
        if value is None or not str(value).strip():
            return None
        try:
            return parse_moment(str(value), self.tz, end_of_day=end, now=self._now())
        except TimeParseError as exc:
            raise InvalidRequest(str(exc)) from exc

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), tz=self.tz)

    def _range(self, since: str | None, until: str | None) -> tuple[int | None, int | None]:
        start, end = self._time(since), self._time(until, end=True)
        if start is not None and end is not None and start >= end:
            raise InvalidRequest("since 必须早于 until。")
        return start, end

    def _resolve_chat(self, scope: ThreadScope, value: str) -> ThreadInfo:
        """A visible thread from an id (``oc_…`` or ``channel:id``) or a chat name."""
        value = (value or "").strip()
        if not value:
            raise InvalidRequest("请给出会话：群 ID（oc_ 开头）或群名，可先用 list_chats 查。")
        if _FEISHU_CHAT_ID.match(value):
            thread = self.store.get_thread(scope, ThreadKey(CHANNEL_FEISHU, value))
            if thread is None:
                raise NotVisible(CHAT_NOT_VISIBLE)
            return thread
        if ":" in value:  # ``channel:id`` as listed by list_chats for any source
            try:
                thread = self.store.get_thread(scope, ThreadKey.parse(value))
            except ValueError:
                thread = None
            if thread is not None:
                return thread
        candidates = self.store.list_threads(scope, name_query=value)
        exact = [t for t in candidates if value == t.name or value in t.alt_names]
        if len(exact) == 1:
            return exact[0]
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise NotVisible(CHAT_NOT_VISIBLE)
        names = "；".join(f"{t.name}（{t.key.external_id}）" for t in (exact or candidates)[:8])
        raise InvalidRequest(f"「{value}」对应多个会话：{names}。请改用群 ID。")

    def _names(self, scope: ThreadScope) -> dict[ThreadKey, str]:
        return {t.key: t.name for t in self.store.list_threads(scope)}

    def _chat_view(self, thread: ThreadInfo, projects: list[str] | None = None) -> ChatView:
        return ChatView(
            chat_id=thread.key.external_id,
            name=thread.name,
            other_names=list(thread.alt_names),
            status=thread.status,
            message_count=thread.message_count,
            first_time=iso_ms(thread.first_ts, self.tz),
            last_time=iso_ms(thread.last_ts, self.tz),
            doc_count=thread.doc_count,
            projects=projects if projects is not None else list(self._projects_of(thread.key)),
            resource_uri=chat_uri(thread.key.external_id),
        )

    def _projects_of(self, key: ThreadKey) -> tuple[str, ...]:
        return self._project_names.projects_of(key) if self._project_names is not None else ()

    def _no_project_threads(self, principal: Principal, project: str) -> str:
        """Why a project filter found nothing, naming only projects of threads the caller can read."""
        readable = self.store.list_threads(self._scope(principal, include_dissolved=True))
        mine = sorted({name for t in readable for name in self._projects_of(t.key)})
        hint = f"你能读的群登记在这些项目下：{'、'.join(mine)}。" if mine else "你能读的群都没有登记到项目下。"
        return (f"项目「{project}」下没有你能读的群（群要登记在这个项目下、对 AI 开放，"
                f"且你在 chatlogger 里配置过；项目名要和 PM 助理里的一致）。{hint}")

    def citation(self, key: ThreadKey, chat_name: str, sender: str, ts: int) -> str:
        label = CHANNEL_LABELS.get(key.channel, key.channel)
        return f"{label}·{chat_name}·{sender or '未知发言人'}·{format_ms(ts, self.tz, seconds=False)}"

    def _message_view(self, message: StoredMessage, chat_name: str, *, content: str | None = None,
                      truncated: bool | None = None) -> MessageView:
        if content is None:
            content, truncated = truncate(display_markdown(message.text_md), self.settings.message_max_chars)
        chat_id = message.thread.external_id
        return MessageView(
            chat_id=chat_id,
            chat_name=chat_name,
            msg_id=message.msg_id,
            pos=message.seq,
            time=iso_ms(message.ts, self.tz) or "",
            sender=message.sender_name,
            sender_id=message.sender_id,
            kind=message.kind,
            untrusted_content=content,
            truncated=bool(truncated),
            attachments=[AttachmentView(a.kind, a.name, a.size, a.available) for a in message.attachments],
            docs=[self._doc_link(r.token, r.title, r.url, bool(r.snapshot_ref)) for r in message.doc_refs],
            citation=self.citation(message.thread, chat_name, message.sender_name, message.ts),
            resource_uri=message_uri(chat_id, message.msg_id),
        )

    @staticmethod
    def _doc_link(token: str, title: str | None, url: str | None, cached: bool) -> DocLinkView:
        return DocLinkView(token, title, url, cached, doc_uri(token) if cached else None)

    def _context_line(self, message: StoredMessage) -> ContextLine:
        text, cut = truncate(" ".join(message.text.split()), max(40, self.settings.snippet_chars // 2))
        return ContextLine(message.msg_id, iso_ms(message.ts, self.tz) or "", message.sender_name, text, cut)

    def _kinds(self, types: Iterable[str] | None) -> frozenset[str] | None:
        if not types:
            return None
        wanted = frozenset(t.strip().lower() for t in types if t and t.strip())
        unknown = wanted - set(MESSAGE_KINDS)
        if unknown:
            raise InvalidRequest(f"不认识的消息类型 {sorted(unknown)}；可选：{', '.join(sorted(MESSAGE_KINDS))}。")
        return wanted or None

    # ----- list_chats -----

    def list_chats(
        self,
        principal: Principal,
        *,
        query: str | None = None,
        active_since: str | None = None,
        include_dissolved: bool = False,
        limit: int | None = None,
        project: str | None = None,
    ) -> ChatList:
        """Chats the caller may read, most recently active first."""
        args = {"query": query, "active_since": active_since, "include_dissolved": include_dissolved,
                "limit": limit, "project": project}

        def run(call: _Call) -> ChatList:
            scope = self._scope(principal, include_dissolved=include_dissolved, project=project)
            threads = self.store.list_threads(
                scope,
                name_query=(query or "").strip() or None,
                active_since=self._time(active_since),
                limit=_clamp(limit, self.settings.search_max_limit, 1000),
            )
            call.count = len(threads)
            call.threads.update(t.key.external_id for t in threads)
            notes = []
            if not threads:
                if project is not None:
                    notes.append(self._no_project_threads(principal, project))
                elif not query and not active_since:
                    notes.append(
                        "没有可读的会话。会话默认不对 AI 开放，需要管理员用 `python -m chatlog_core expose on` 开放，"
                        "并且只能看到你自己在 chatlogger 里配置过的群。"
                    )
                else:
                    notes.append("没有符合条件的会话；可以换个名称片段，或去掉 active_since。")
            return ChatList([self._chat_view(t) for t in threads], notes)

        return self._run(principal, "list_chats", args, run)

    # ----- search_messages -----

    def search_messages(
        self,
        principal: Principal,
        *,
        query: str,
        chat: str | None = None,
        sender: str | None = None,
        since: str | None = None,
        until: str | None = None,
        types: list[str] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        include_dissolved: bool = False,
        project: str | None = None,
    ) -> SearchResult:
        """Messages containing every term of ``query``, newest first."""
        args = {"query": query, "chat": chat, "sender": sender, "since": since, "until": until,
                "types": types, "limit": limit, "cursor": bool(cursor), "include_dissolved": include_dissolved,
                "project": project}

        def run(call: _Call) -> SearchResult:
            terms = search_terms(query)
            if not terms:
                raise InvalidRequest("query 不能为空：写要找的词，多个词用空格分开（都要出现），整句用引号。")
            size = _clamp(limit, self.settings.search_default_limit, self.settings.search_max_limit)
            # a chat named explicitly is searchable whatever its status, as in read_messages
            scope = self._scope(principal, include_dissolved=include_dissolved or bool(chat), project=project)
            thread = self._resolve_chat(scope, chat) if chat else None
            start, end = self._range(since, until)
            kinds = self._kinds(types)
            notes: list[str] = []
            if (
                self.settings.short_query_days > 0
                and all(len(t) < self.store.min_fts_chars for t in terms)
                and thread is None and start is None and end is None
            ):
                start = to_ms(self._now() - timedelta(days=self.settings.short_query_days))
                notes.append(f"检索词都少于 {self.store.min_fts_chars} 个字，只查了最近 {self.settings.short_query_days} 天；"
                             "要查更早的请给 since 或指定会话。")
            flt = MessageFilter(since=start, until=end, sender=(sender or "").strip() or None, kinds=kinds,
                                thread=thread.key if thread else None)
            params = {"terms": [t.lower() for t in terms], "chat": str(flt.thread or ""), "sender": flt.sender,
                      "since": start, "until": end, "kinds": sorted(kinds or ()), "dissolved": include_dissolved,
                      "project": project}
            after = _state_position(decode_cursor(cursor, "search", params)) if cursor else None
            found = self.store.search(scope, terms, flt, limit=size + 1, after=after, newest_first=True)
            names = self._names(scope)
            budget = _Budget(self.settings.max_chars)
            hits: list[SearchHit] = []
            stopped = False
            for message in found[:size]:
                text, cut = snippet(message.text, terms, self.settings.snippet_chars)
                earlier, later = self.store.neighbors(scope, message, before=1, after=1)
                before = [self._context_line(m) for m in earlier]
                after_lines = [self._context_line(m) for m in later]
                if not budget.take(len(text) + sum(len(c.untrusted_content) for c in (*before, *after_lines))):
                    stopped = True
                    break
                name = names.get(message.thread, message.thread.external_id)
                hits.append(SearchHit(self._message_view(message, name, content=text, truncated=cut), before, after_lines))
            more = stopped or len(found) > size
            next_cursor = None
            if more and hits:
                last = found[len(hits) - 1]
                next_cursor = encode_cursor("search", params, _position_state(Position.of(last)))
            if stopped:
                notes.append(f"本页正文已到上限（{self.settings.max_chars} 字），用 next_cursor 继续。")
            doc_hits: list[DocHit] = []
            if cursor is None and flt.sender is None and kinds is None:
                doc_scope = scope.narrowed([thread.key]) if thread else scope
                for doc in self.store.search_docs(doc_scope, terms, limit=DOC_HITS):
                    text, _ = snippet(doc.text_md, terms, self.settings.snippet_chars)
                    doc_hits.append(DocHit(doc.token, doc.title, doc.thread.external_id,
                                           names.get(doc.thread, doc.thread.external_id), doc.url, text,
                                           doc_uri(doc.token)))
            if not hits and not doc_hits:
                if project is not None and not self.store.list_threads(scope, limit=1):
                    notes.append(self._no_project_threads(principal, project))
                else:
                    notes.append("没有找到。可以换同义词、减少检索词、放宽时间范围，或用 list_chats 确认会话已开放。")
            call.count = len(hits) + len(doc_hits)
            call.threads.update(h.message.chat_id for h in hits)
            call.threads.update(d.chat_id for d in doc_hits)
            return SearchResult(query, hits, doc_hits, next_cursor, stopped, notes)

        return self._run(principal, "search_messages", args, run)

    # ----- read_messages -----

    def read_messages(
        self,
        principal: Principal,
        *,
        chat: str,
        around_msg_id: str | None = None,
        window: int | None = None,
        since: str | None = None,
        until: str | None = None,
        from_pos: int | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> ReadResult:
        """Messages of one chat in time order: around a message, in a time range, or from a position."""
        args = {"chat": chat, "around_msg_id": around_msg_id, "window": window, "since": since, "until": until,
                "from_pos": from_pos, "limit": limit, "cursor": bool(cursor)}

        def run(call: _Call) -> ReadResult:
            modes = [m for m, on in (("around_msg_id", around_msg_id), ("since/until", since or until),
                                     ("from_pos", from_pos is not None)) if on]
            if len(modes) > 1:
                raise InvalidRequest(f"{' 和 '.join(modes)} 只能选一种读法。")
            scope = self._scope(principal, include_dissolved=True)
            thread = self._resolve_chat(scope, chat)
            size = _clamp(limit, self.settings.read_default_limit, self.settings.read_max_limit)
            notes: list[str] = []
            start, end = self._range(since, until)
            flt = MessageFilter(thread=thread.key, until=end)
            params = {"chat": str(thread.key), "until": end}
            prefix: list[StoredMessage] = []
            if cursor:
                after: Position | None = _state_position(decode_cursor(cursor, "read", params))
            elif around_msg_id:
                target = self.store.message(scope, thread.key, around_msg_id.strip())
                if target is None:
                    raise NotVisible(f"会话「{thread.name}」里没有 msg_id 为 {around_msg_id} 的消息。")
                span = _clamp(window, DEFAULT_WINDOW, MAX_WINDOW, minimum=0)
                earlier, _ = self.store.neighbors(scope, target, before=span, after=0)
                prefix = earlier
                after = Position.before(target)
                size = min(size, span + 1)
            elif from_pos is not None:
                first = self.store.seek_seq(scope, thread.key, int(from_pos))
                if first is None:
                    return self._finish_read(call, thread, [], None, False,
                                             [f"没有位置（pos）≥ {from_pos} 的消息；最大位置是 {thread.max_seq}。"])
                after = Position.before(first)
            elif start is not None or end is not None:
                after = Position(start, -1, -1) if start is not None else None
            else:
                latest = self.store.messages(scope, flt, limit=size, newest_first=True)
                latest.reverse()
                if latest and thread.first_ts is not None and latest[0].ts > thread.first_ts:
                    first_time = format_ms(latest[0].ts, self.tz)
                    notes.append(f"这是最近 {len(latest)} 条；更早的消息用 until=\"{first_time}\" 继续往前读。")
                return self._page(call, thread, latest, len(latest), params, notes, forward=False)
            found = self.store.messages(scope, flt, limit=size + 1, after=after)
            if prefix:
                found = prefix + found
                size += len(prefix)
            return self._page(call, thread, found, size, params, notes, forward=True)

        return self._run(principal, "read_messages", args, run)

    def _page(self, call: _Call, thread: ThreadInfo, found: list[StoredMessage], size: int,
              params: dict[str, Any], notes: list[str], *, forward: bool) -> ReadResult:
        budget = _Budget(self.settings.max_chars)
        views: list[MessageView] = []
        stopped = False
        for message in found[:size]:
            view = self._message_view(message, thread.name)
            if not budget.take(len(view.untrusted_content)):
                stopped = True
                break
            views.append(view)
        more = stopped or len(found) > size
        next_cursor = None
        if forward and more and views:
            next_cursor = encode_cursor("read", params, _position_state(Position.of(found[len(views) - 1])))
        if stopped:
            notes.append(f"本页正文已到上限（{self.settings.max_chars} 字），用 next_cursor 继续。")
        return self._finish_read(call, thread, views, next_cursor, stopped, notes)

    @staticmethod
    def _finish_read(call: _Call, thread: ThreadInfo, views: list[MessageView], next_cursor: str | None,
                     truncated: bool, notes: list[str]) -> ReadResult:
        call.count = len(views)
        call.threads.add(thread.key.external_id)
        return ReadResult(thread.key.external_id, thread.name, views, next_cursor, truncated, notes)

    # ----- chat_digest -----

    def chat_digest(
        self,
        principal: Principal,
        *,
        chat: str,
        date: str | None = None,
        since: str | None = None,
        until: str | None = None,
        cursor: str | None = None,
    ) -> DigestResult:
        """One chat's messages over a day or a few days, grouped by day, with statistics."""
        args = {"chat": chat, "date": date, "since": since, "until": until, "cursor": bool(cursor)}

        def run(call: _Call) -> DigestResult:
            scope = self._scope(principal, include_dissolved=True)
            thread = self._resolve_chat(scope, chat)
            notes: list[str] = []
            if date and (since or until):
                raise InvalidRequest("date 和 since/until 只能选一种。")
            if date:
                try:
                    _, start, end = day_bounds(date, self.tz, now=self._now())
                except TimeParseError as exc:
                    raise InvalidRequest(str(exc)) from exc
            elif since or until:
                start, end = self._range(since, until)
                end = end if end is not None else to_ms(self._now()) + 1
                if start is None:
                    start = end - 86_400_000
            else:
                if thread.last_ts is None:
                    raise InvalidRequest(f"会话「{thread.name}」还没有消息。")
                last_day = from_ms(thread.last_ts, self.tz).date().isoformat()
                _, start, end = day_bounds(last_day, self.tz, now=self._now())
                notes.append(f"没有指定日期，给出的是最近有消息的一天（{last_day}）。")
            limit_ms = (self.settings.digest_max_days + 1) * 86_400_000
            if end - start > limit_ms:
                raise InvalidRequest(f"时间范围最长 {self.settings.digest_max_days} 天；请缩小范围或分几次调用。")
            flt = MessageFilter(thread=thread.key, since=start, until=end)
            everything = self.store.messages(scope, flt, limit=DIGEST_SCAN_LIMIT)
            if len(everything) >= DIGEST_SCAN_LIMIT:
                notes.append(f"这段时间消息超过 {DIGEST_SCAN_LIMIT} 条，统计只覆盖前 {DIGEST_SCAN_LIMIT} 条。")
            params = {"chat": str(thread.key), "since": start, "until": end}
            first = 0
            if cursor:
                pos = _state_position(decode_cursor(cursor, "digest", params))
                first = next((i for i, m in enumerate(everything)
                              if (m.ts, m.ordinal, m.row_id) > (pos.ts, pos.ordinal, pos.row_id)), len(everything))
            senders: dict[str, int] = {}
            per_day: dict[str, int] = {}
            docs: dict[str, DocLinkView] = {}
            attachments: list[AttachmentMention] = []
            for m in everything:
                senders[m.sender_name or "未知发言人"] = senders.get(m.sender_name or "未知发言人", 0) + 1
                day = from_ms(m.ts, self.tz).date().isoformat()
                per_day[day] = per_day.get(day, 0) + 1
                for ref in m.doc_refs:
                    if ref.token not in docs or (ref.snapshot_ref and not docs[ref.token].cached):
                        docs[ref.token] = self._doc_link(ref.token, ref.title, ref.url, bool(ref.snapshot_ref))
                for a in m.attachments:
                    attachments.append(AttachmentMention(m.msg_id, iso_ms(m.ts, self.tz) or "", m.sender_name,
                                                         a.kind, a.name, a.size, a.available))
            budget = _Budget(self.settings.max_chars)
            page: list[MessageView] = []
            stopped = False
            for message in everything[first : first + self.settings.read_max_limit]:
                view = self._message_view(message, thread.name)
                if not budget.take(len(view.untrusted_content)):
                    stopped = True
                    break
                page.append(view)
            shown_until = first + len(page)
            next_cursor = None
            if shown_until < len(everything) and page:
                next_cursor = encode_cursor("digest", params,
                                            _position_state(Position.of(everything[shown_until - 1])))
                notes.append(f"本页列出第 {first + 1}–{shown_until} 条，共 {len(everything)} 条；用 next_cursor 继续。")
            grouped: dict[str, list[MessageView]] = {}
            for view in page:
                grouped.setdefault(view.time[:10], []).append(view)
            days = [DigestDay(day, per_day[day], grouped[day]) for day in sorted(grouped)]
            if not everything:
                notes.append("这段时间没有消息。")
            call.count = len(page)
            call.threads.add(thread.key.external_id)
            return DigestResult(
                chat_id=thread.key.external_id,
                chat_name=thread.name,
                since=iso_ms(start, self.tz) or "",
                until=iso_ms(end, self.tz) or "",
                message_count=len(everything),
                senders=[SenderStat(s, n) for s, n in sorted(senders.items(), key=lambda kv: (-kv[1], kv[0]))],
                docs=list(docs.values()),
                attachments=attachments,
                days=days,
                next_cursor=next_cursor,
                truncated=stopped,
                notes=notes,
            )

        return self._run(principal, "chat_digest", args, run)

    # ----- get_doc_snapshot -----

    def get_doc_snapshot(
        self,
        principal: Principal,
        *,
        doc: str,
        offset: int | None = None,
        max_chars: int | None = None,
    ) -> DocSnapshot:
        """A cached cloud document's Markdown, in pieces of at most ``max_chars``."""
        args = {"doc": doc, "offset": offset, "max_chars": max_chars}

        def run(call: _Call) -> DocSnapshot:
            token = doc_token(doc)
            if token is None:
                raise InvalidRequest("doc 需要是飞书文档链接或文档 token（消息结果的 docs[].token）。")
            scope = self._scope(principal, include_dissolved=True)
            stored = self.store.get_doc(scope, token)
            if stored is None:
                raise NotVisible("找不到这份文档的快照，或它所在的会话没有对你开放。只有消息里带「已缓存」的文档才有快照。")
            result = self._doc_piece(stored, offset or 0, max_chars, scope)
            call.count = 1
            call.threads.add(result.chat_id)
            return result

        return self._run(principal, "get_doc_snapshot", args, run)

    def _doc_piece(self, stored: StoredDoc, offset: int, max_chars: int | None, scope: ThreadScope) -> DocSnapshot:
        text = stored.text_md
        size = _clamp(max_chars, self.settings.max_chars, self.settings.max_chars, minimum=500)
        offset = max(0, min(int(offset), len(text)))
        end = min(len(text), offset + size)
        if end < len(text):
            cut = text.rfind("\n", offset + size * 7 // 10, end)
            end = cut + 1 if cut > offset else end
        thread = self.store.get_thread(scope, stored.thread)
        return DocSnapshot(
            token=stored.token,
            title=stored.title,
            url=stored.url,
            chat_id=stored.thread.external_id,
            chat_name=thread.name if thread else stored.thread.external_id,
            cached_at=iso_ms(stored.mtime, self.tz),
            total_chars=len(text),
            offset=offset,
            next_offset=end if end < len(text) else None,
            untrusted_content=text[offset:end],
            resource_uri=doc_uri(stored.token),
        )

    # ----- resources -----

    def chat_card(self, principal: Principal, chat_id: str) -> ChatCard:
        """Overview of one chat: name, time range, most active senders, cached documents."""

        def run(call: _Call) -> ChatCard:
            scope = self._scope(principal, include_dissolved=True)
            thread = self._resolve_chat(scope, chat_id)
            senders = self.store.sender_counts(scope, MessageFilter(thread=thread.key), limit=15)
            docs = self.store.docs(scope, thread.key)
            call.count = 1
            call.threads.add(thread.key.external_id)
            return ChatCard(
                self._chat_view(thread),
                [SenderStat(s.name, s.count) for s in senders],
                [self._doc_link(d.token, d.title, d.url, True) for d in docs],
            )

        return self._run(principal, "resource:chat", {"chat": chat_id}, run)

    def doc_resource(self, principal: Principal, token: str) -> DocSnapshot:
        return self.get_doc_snapshot(principal, doc=token)

    def exposed_chats(self, principal: Principal) -> ChatList:
        """Chats the caller may read (``resources/list``)."""
        return self.list_chats(principal, limit=1000)
