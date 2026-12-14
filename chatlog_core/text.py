"""Text helpers: Markdown to plain text, search terms, snippets, time parsing."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_CACHED_DOC_LINK = re.compile(r"\s*\[📄缓存\]\([^)]*\)")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]*)\)")
_HTML_TAG = re.compile(r"</?(?:u|b|i|s|em|strong|br|span|font)\b[^>]*>", re.I)
_EMPHASIS = re.compile(r"(\*\*|__|~~)(.+?)\1", re.S)
_ITALIC = re.compile(r"(?<![*\w])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![*\w])")
_HEADING = re.compile(r"^#{1,6}\s+", re.M)
_QUOTE = re.compile(r"^>\s?", re.M)
_FENCE = re.compile(r"^```[^\n]*$", re.M)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_BLANKS = re.compile(r"\n{3,}")
_LOCAL_ATTACHMENT = re.compile(r"\[((?:📎|🎬) [^\]]+?)\]\(assets/[^)]*\)")
DOC_URL = re.compile(
    r"https?://[A-Za-z0-9.-]*(?:feishu\.cn|larksuite\.com|larkoffice\.com)/"
    r"(?:docx|wiki|docs|sheets|base|mindnotes|file)/([A-Za-z0-9]{8,})[^\s)\]>\"'，。；）]*"
)
"""A Feishu/Lark cloud document link; group 1 is the document token."""
_DOC_TOKEN = re.compile(r"^[A-Za-z0-9]{6,}$")
_SPACES = re.compile(r"[ \t ]+")


def strip_comments(markdown: str) -> str:
    """Remove HTML comments (archive metadata such as ``msg_pos``) from Markdown."""
    return _COMMENT.sub("", markdown)


def markdown_to_text(markdown: str) -> str:
    """Plain text of a message body, for search and snippets.

    Images become ``[图片]``, links keep their text, emphasis and quote marks
    are dropped, local snapshot links (``[📄缓存](...)``) are removed.
    """
    text = strip_comments(markdown)
    text = _CACHED_DOC_LINK.sub("", text)
    text = _IMAGE.sub(lambda m: "[图片]" if m.group(1) in ("", "图片") else f"[图片:{m.group(1)}]", text)
    text = _LINK.sub(lambda m: m.group(1) or m.group(2), text)
    text = text.replace("&nbsp;", " ")
    text = _HTML_TAG.sub("", text)
    text = _FENCE.sub("", text)
    text = _INLINE_CODE.sub(r"\1", text)
    for _ in range(2):  # nested emphasis such as **~~x~~**
        text = _EMPHASIS.sub(r"\2", text)
    text = _ITALIC.sub(r"\1", text)
    text = _HEADING.sub("", text)
    text = _QUOTE.sub("", text)
    lines = [_SPACES.sub(" ", line).strip() for line in text.split("\n")]
    return _BLANKS.sub("\n\n", "\n".join(lines)).strip()


def display_markdown(markdown: str) -> str:
    """A message body as handed to clients: the original Markdown minus archive internals.

    Drops HTML comments and local snapshot links, turns local images and
    attachments into plain labels (their paths mean nothing outside the archive)
    and writes other links as ``text (url)`` so nothing renders as a clickable
    instruction. Everything else is kept verbatim.
    """
    text = strip_comments(markdown)
    text = _CACHED_DOC_LINK.sub("", text)
    text = _IMAGE.sub(lambda m: "[图片]" if m.group(1) in ("", "图片") else f"[图片:{m.group(1)}]", text)
    text = _LOCAL_ATTACHMENT.sub(r"[\1]", text)
    text = _LINK.sub(lambda m: m.group(2) if m.group(1) in ("", m.group(2)) else f"{m.group(1)} ({m.group(2)})", text)
    return _BLANKS.sub("\n\n", text).strip()


def doc_token(value: str) -> str | None:
    """The document token in a Feishu/Lark document URL, or ``value`` itself if it is a bare token."""
    value = (value or "").strip()
    if match := DOC_URL.search(value):
        return match.group(1)
    return value if _DOC_TOKEN.match(value) else None


def search_terms(query: str) -> tuple[str, ...]:
    """Split a query into terms (whitespace separated, quotes keep phrases together)."""
    terms: list[str] = []
    for quoted, bare in re.findall(r'"([^"]+)"|(\S+)', query or ""):
        term = (quoted or bare).strip()
        if term and term.lower() not in (t.lower() for t in terms):
            terms.append(term)
    return tuple(terms)


def snippet(text: str, terms: tuple[str, ...], width: int) -> tuple[str, bool]:
    """A window of about ``width`` characters around the first term found.

    Returns ``(snippet, truncated)``.
    """
    flat = text.replace("\n", " ⏎ ")
    if len(flat) <= width:
        return flat, False
    lower = flat.lower()
    hits = [lower.find(t.lower()) for t in terms]
    hits = [h for h in hits if h >= 0]
    center = min(hits) if hits else 0
    start = max(0, min(center - width // 3, len(flat) - width))
    end = start + width
    out = flat[start:end]
    return ("…" if start else "") + out + ("…" if end < len(flat) else ""), True


def truncate(text: str, limit: int) -> tuple[str, bool]:
    """Cut ``text`` to ``limit`` characters; returns ``(text, truncated)``."""
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "…", True


def like_pattern(term: str) -> str:
    """A ``LIKE ... ESCAPE '\\'`` pattern matching ``term`` as a substring."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def fts_phrase(term: str) -> str:
    """``term`` quoted as an FTS5 phrase."""
    return '"' + term.replace('"', '""') + '"'


# ----- time -----

_DATE_ONLY = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}$")
_RELATIVE_DAYS = re.compile(r"^(\d{1,4})\s*d$", re.I)


class TimeParseError(ValueError):
    """A time expression could not be understood."""


def to_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def from_ms(ms: int, tz: tzinfo) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=tz)


def format_ms(ms: int | None, tz: tzinfo, *, seconds: bool = True) -> str | None:
    """``YYYY-MM-DD HH:MM[:SS]`` in ``tz``."""
    if ms is None:
        return None
    return from_ms(ms, tz).strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def _day_of(value: str, tz: tzinfo, now: datetime) -> date | None:
    """The calendar day named by ``value`` (``YYYY-MM-DD``, today, yesterday, ``Nd``), else ``None``."""
    lowered = value.strip().lower()
    today = now.astimezone(tz).date()
    if lowered in ("today", "今天"):
        return today
    if lowered in ("yesterday", "昨天"):
        return today - timedelta(days=1)
    if match := _RELATIVE_DAYS.match(lowered):
        return today - timedelta(days=int(match.group(1)))
    if _DATE_ONLY.match(lowered):
        try:
            return date.fromisoformat("-".join(part.zfill(2) for part in lowered.split("-")))
        except ValueError as exc:
            raise TimeParseError(f"不是有效日期：{value!r}") from exc
    return None


def parse_moment(value: str, tz: tzinfo, *, end_of_day: bool = False, now: datetime | None = None) -> int:
    """Parse a time expression into epoch ms.

    Accepts ``YYYY-MM-DD`` (start of that day, or the start of the next day
    when ``end_of_day``), ``YYYY-MM-DD HH:MM[:SS]``, ISO 8601 with or without
    an offset (no offset means ``tz``), ``today``, ``yesterday`` and ``Nd``
    (N days ago at midnight).
    """
    raw = (value or "").strip()
    if not raw:
        raise TimeParseError("时间为空")
    now = now or datetime.now(tz)
    day = _day_of(raw, tz, now)
    if day is not None:
        if end_of_day:
            day += timedelta(days=1)
        return to_ms(datetime.combine(day, time(), tzinfo=tz))
    try:
        moment = datetime.fromisoformat(raw.replace("/", "-"))
    except ValueError as exc:
        raise TimeParseError(
            f"无法识别的时间 {raw!r}；请用 YYYY-MM-DD、YYYY-MM-DD HH:MM 或带时区的 ISO 8601"
        ) from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    return to_ms(moment)


def day_bounds(value: str, tz: tzinfo, *, now: datetime | None = None) -> tuple[date, int, int]:
    """The calendar day named by ``value`` and its start/end (exclusive) in epoch ms."""
    now = now or datetime.now(tz)
    day = _day_of(value or "", tz, now)
    if day is None:
        raise TimeParseError(f"需要日期（YYYY-MM-DD、today、yesterday 或 Nd），收到 {value!r}")
    start = to_ms(datetime.combine(day, time(), tzinfo=tz))
    end = to_ms(datetime.combine(day + timedelta(days=1), time(), tzinfo=tz))
    return day, start, end


def iso_ms(ms: int | None, tz: tzinfo) -> str | None:
    """ISO 8601 with offset, to the second, in ``tz``."""
    if ms is None:
        return None
    return from_ms(ms, tz).isoformat(timespec="seconds")


def utc_now_iso() -> str:
    """Current UTC time as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
