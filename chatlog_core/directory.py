"""Read-only view of chatlogger's own database (``chatlogger.db``).

Only these columns are ever selected: ``users.id``, ``users.open_id``,
``users.name`` and the configuration columns of ``chats``. Token columns are
never read. The file is opened read-only; when it lives on a read-only mount
and SQLite cannot open its WAL files, it is opened as immutable instead.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from chatlog_core.model import CHANNEL_FEISHU, STATUS_DISSOLVED, STATUS_EXITED, STATUS_NORMAL, ThreadKey

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ThreadMeta:
    """What chatlogger knows about a thread besides its archive."""

    names: tuple[str, ...] = ()
    status: str = STATUS_NORMAL


@runtime_checkable
class ThreadMetaProvider(Protocol):
    """Source of thread names and status kept outside the archive."""

    def thread_meta(self) -> Mapping[ThreadKey, ThreadMeta]:
        ...


def normalize_status(raw: str | None) -> str:
    """Map chatlogger's ``chat_status`` (normal, dissolved, dissolved_save, exited...) to ours."""
    value = (raw or "").strip().lower()
    if value.startswith("dissolved"):
        return STATUS_DISSOLVED
    if value in ("exited", "left", "quit"):
        return STATUS_EXITED
    return STATUS_NORMAL


@dataclass(slots=True)
class _Snapshot:
    signature: tuple[int, int, int, int]
    loaded_at: float
    threads_by_user: dict[str, frozenset[ThreadKey]] = field(default_factory=dict)
    meta: dict[ThreadKey, ThreadMeta] = field(default_factory=dict)
    user_names: dict[str, str] = field(default_factory=dict)


class ChatloggerDirectory:
    """``ChatDirectory`` and ``ThreadMetaProvider`` backed by ``chatlogger.db``."""

    def __init__(self, path: Path, *, ttl: float = 30.0, channel: str = CHANNEL_FEISHU) -> None:
        self.path = Path(path)
        self.ttl = ttl
        self.channel = channel
        self._lock = threading.Lock()
        self._snapshot: _Snapshot | None = None
        self._warned_missing = False

    def threads_of(self, subject: str) -> frozenset[ThreadKey]:
        """Threads the person with this open_id has configured in chatlogger."""
        return self._current().threads_by_user.get(subject, frozenset())

    def thread_owners(self) -> Mapping[ThreadKey, frozenset[str]]:
        """Open_ids of everyone who configured each thread (from the same cached snapshot)."""
        snap = self._current()
        owners: dict[ThreadKey, set[str]] = {}
        for open_id, keys in snap.threads_by_user.items():
            for key in keys:
                owners.setdefault(key, set()).add(open_id)
        return {key: frozenset(people) for key, people in owners.items()}

    def thread_meta(self) -> Mapping[ThreadKey, ThreadMeta]:
        return self._current().meta

    def user_name(self, subject: str) -> str | None:
        return self._current().user_names.get(subject)

    def _signature(self) -> tuple[int, int, int, int]:
        def stat(path: Path) -> tuple[int, int]:
            try:
                st = path.stat()
                return st.st_mtime_ns, st.st_size
            except OSError:
                return 0, 0

        return (*stat(self.path), *stat(self.path.with_name(self.path.name + "-wal")))

    def _current(self) -> _Snapshot:
        with self._lock:
            snap = self._snapshot
            now = time.monotonic()
            if snap is not None and now - snap.loaded_at < self.ttl:
                return snap
            signature = self._signature()
            if snap is not None and snap.signature == signature:
                snap.loaded_at = now
                return snap
            self._snapshot = self._load(signature, now)
            return self._snapshot

    def _open(self) -> sqlite3.Connection:
        uri = self.path.resolve().as_uri()
        try:
            conn = sqlite3.connect(f"{uri}?mode=ro", uri=True, timeout=10)
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return conn
        except sqlite3.OperationalError:
            # Read-only mount without the WAL side files: read the file as a snapshot.
            return sqlite3.connect(f"{uri}?immutable=1", uri=True, timeout=10)

    def _load(self, signature: tuple[int, int, int, int], now: float) -> _Snapshot:
        snap = _Snapshot(signature=signature, loaded_at=now)
        if not self.path.is_file():
            if not self._warned_missing:
                log.warning("chatlogger database %s not found; no person has configured threads", self.path)
                self._warned_missing = True
            return snap
        try:
            conn = self._open()
        except sqlite3.Error as exc:
            log.error("cannot open chatlogger database %s: %s", self.path, exc)
            return snap
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(chats)")}
            if not {"user_id", "chat_id"} <= columns:
                log.error("chatlogger database %s has no usable chats table", self.path)
                return snap
            name = "c.chat_name" if "chat_name" in columns else "NULL"
            feishu_name = "c.feishu_name" if "feishu_name" in columns else "NULL"
            status = "c.chat_status" if "chat_status" in columns else "NULL"
            rows = conn.execute(
                f"SELECT u.open_id, u.name, c.chat_id, {name}, {feishu_name}, {status}"
                " FROM chats c JOIN users u ON u.id = c.user_id"
            ).fetchall()
        except sqlite3.Error as exc:
            log.error("cannot read chatlogger database %s: %s", self.path, exc)
            return snap
        finally:
            conn.close()
        by_user: dict[str, set[ThreadKey]] = {}
        names: dict[ThreadKey, list[str]] = {}
        statuses: dict[ThreadKey, set[str]] = {}
        for open_id, user_name, chat_id, chat_name, feishu, raw_status in rows:
            if not open_id or not chat_id:
                continue
            key = ThreadKey(self.channel, chat_id)
            by_user.setdefault(open_id, set()).add(key)
            if user_name:
                snap.user_names[open_id] = user_name
            for value in (feishu, chat_name):
                if value and value != chat_id and value not in names.setdefault(key, []):
                    names[key].append(value)
            statuses.setdefault(key, set()).add(normalize_status(raw_status))
        snap.threads_by_user = {user: frozenset(keys) for user, keys in by_user.items()}
        for key, found in statuses.items():
            status = STATUS_DISSOLVED if STATUS_DISSOLVED in found else (
                STATUS_EXITED if found == {STATUS_EXITED} else STATUS_NORMAL
            )
            snap.meta[key] = ThreadMeta(tuple(names.get(key, ())), status)
        return snap
