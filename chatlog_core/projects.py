"""``ProjectLinks``: which threads belong to which pm-assist projects, synced over HTTP.

pm-assist is the source of truth for project membership and for "open with the
project" (the project has 聊天记录 open to AI and the thread is not separately
closed there); this service only mirrors it. The sync request lists every
indexed thread with its owners and local whitelist state — never message text —
and the reply says which threads are registered to which projects and which of
them are open via their project.

A reply counts only until ``ttl`` seconds after it arrived. After that project
data is stale: threads opened only via a project are treated as closed (fail
closed) and ``project`` filters stop working until the next successful sync.
The local whitelist keeps working regardless: 开放 = 本地 on ∪（随项目开放 − 本地 off）,
a rule applied in one place only (``access.WhitelistPolicy``).
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from chatlog_core.http import http_post_json
from chatlog_core.model import ThreadKey
from chatlog_core.store.base import MessageStore, ThreadScope

log = logging.getLogger(__name__)

REPLY_MAX_BYTES = 1024 * 1024
"""Sync replies larger than this are rejected (PM 助理 says at most 5000 threads)."""
MAX_THREADS = 5000
"""At most this many threads per request; beyond that the most recently active."""
NAME_MAX_CHARS = 200
SYNC_TIMEOUT = 10.0


def _default_send(url: str, secret: str, body: dict, timeout: float) -> dict:
    return http_post_json(url, secret, body, timeout, max_bytes=REPLY_MAX_BYTES)


@runtime_checkable
class OwnerDirectory(Protocol):
    """Who has configured which threads in chatlogger (the cached snapshot)."""

    def thread_owners(self) -> Mapping[ThreadKey, frozenset[str]]:
        ...


@runtime_checkable
class ExposureState(Protocol):
    """The local whitelist, both directions."""

    def exposed(self) -> frozenset[ThreadKey]:
        ...

    def closed(self) -> frozenset[ThreadKey]:
        ...


@runtime_checkable
class ProjectNames(Protocol):
    """The part of the project registry the service layer shows in results."""

    def projects_of(self, key: ThreadKey) -> tuple[str, ...]:
        ...


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Outcome of one sync attempt."""

    threads_sent: int = 0
    registered: int = 0
    opened: int = 0
    seconds: float = 0.0
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectSyncStatus:
    """What the CLI needs to know about the state of the mirror."""

    synced: bool
    """A sync has ever succeeded in this process."""
    stale: bool
    last_success: float | None
    ttl: float | None
    last_error: str | None
    projects: tuple[str, ...] = ()
    registered: int = 0
    opened: int = 0


@dataclass(frozen=True, slots=True)
class _Snapshot:
    loaded_at: float
    ttl: float
    projects: tuple[str, ...]
    project_open: frozenset[ThreadKey]
    by_project: dict[str, frozenset[ThreadKey]] = field(default_factory=dict)
    projects_of: dict[ThreadKey, tuple[str, ...]] = field(default_factory=dict)

    def expired(self, now: float) -> bool:
        return now - self.loaded_at > self.ttl


class _ReplyError(ValueError):
    """The reply does not match the agreed shape (the message never quotes the reply)."""


class ProjectLinks:
    """In-memory mirror of pm-assist's project registry, refreshed by ``sync()``.

    Thread-safe: ``sync`` swaps the snapshot atomically and every reader gets a
    consistent view. The clock and the HTTP sender are injectable for tests.
    """

    def __init__(
        self,
        url: str,
        secret: str,
        *,
        store: MessageStore,
        directory: OwnerDirectory,
        exposure: ExposureState,
        clock: Callable[[], float] = time.time,
        send: Callable[[str, str, dict, float], dict] | None = None,
    ) -> None:
        self.url = url
        self.secret = secret
        self.store = store
        self.directory = directory
        self.exposure = exposure
        self._clock = clock
        self._send = send or _default_send
        self._lock = threading.Lock()
        self._snapshot: _Snapshot | None = None
        self._last_error: str | None = None
        self._stale_warned = False

    # ----- sync -----

    def sync(self) -> SyncResult:
        """POST the thread list to pm-assist and adopt its reply on success.

        Failures keep the previous snapshot and are reported in the result
        (and by ``status()``); they never raise.
        """
        started = time.perf_counter()
        body = self._request_body()
        try:
            reply = self._send(self.url, self.secret, body, SYNC_TIMEOUT)
            snapshot = self._parse(reply, self._clock())
        except urllib.error.HTTPError as exc:
            return self._failed(body, started, f"HTTP {exc.code}")
        except json.JSONDecodeError:
            return self._failed(body, started, "invalid JSON")
        except _ReplyError as exc:
            return self._failed(body, started, str(exc))
        except ValueError as exc:
            return self._failed(body, started, str(exc) or type(exc).__name__)
        except Exception as exc:  # network error, timeout, ...
            return self._failed(body, started, type(exc).__name__)
        with self._lock:
            recovered = self._stale_warned
            self._snapshot = snapshot
            self._last_error = None
            self._stale_warned = False
        if recovered:
            log.warning("projects: sync succeeded again; project-based openness and project filters work again")
        return SyncResult(
            threads_sent=len(body["threads"]),
            registered=len(snapshot.projects_of),
            opened=len(snapshot.project_open),
            seconds=time.perf_counter() - started,
        )

    def _failed(self, body: dict, started: float, reason: str) -> SyncResult:
        with self._lock:
            self._last_error = reason
        log.warning("projects sync to %s failed: %s; keeping the previous data", self.url, reason)
        return SyncResult(threads_sent=len(body["threads"]), seconds=time.perf_counter() - started, error=reason)

    def _request_body(self) -> dict:
        threads = self.store.list_threads(ThreadScope.everything())
        if len(threads) > MAX_THREADS:
            log.warning("projects: %d indexed threads; sending only the %d most recently active",
                        len(threads), MAX_THREADS)
            threads = threads[:MAX_THREADS]
        owners = self.directory.thread_owners()
        exposed = self.exposure.exposed()
        closed = self.exposure.closed()
        rows = []
        for thread in threads:
            local = "on" if thread.key in exposed else ("off" if thread.key in closed else "")
            rows.append({
                "channel": thread.key.channel,
                "chat_id": thread.key.external_id,
                "name": thread.name[:NAME_MAX_CHARS],
                "status": thread.status,
                "owners": sorted(owners.get(thread.key, frozenset())),
                "last_ts": thread.last_ts,
                "message_count": thread.message_count,
                "local": local,
            })
        return {"threads": rows}

    @staticmethod
    def _parse(reply: object, now: float) -> _Snapshot:
        """Validate the reply strictly; anything unexpected is a failed sync."""
        if not isinstance(reply, dict):
            raise _ReplyError("reply is not an object")
        rows = reply.get("threads")
        projects = reply.get("projects")
        ttl = reply.get("ttl")
        if not isinstance(rows, list):
            raise _ReplyError("threads must be a list")
        if not isinstance(projects, list) or not all(isinstance(p, str) and p for p in projects):
            raise _ReplyError("projects must be a list of project names")
        if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl <= 0:
            raise _ReplyError("ttl must be a positive number of seconds")
        open_keys: set[ThreadKey] = set()
        by_project: dict[str, set[ThreadKey]] = {}
        projects_of: dict[ThreadKey, tuple[str, ...]] = {}
        for i, row in enumerate(rows):
            where = f"threads[{i}]"
            if not isinstance(row, dict):
                raise _ReplyError(f"{where} is not an object")
            channel = row.get("channel")
            chat_id = row.get("chat_id")
            names = row.get("projects")
            is_open = row.get("open")
            if not isinstance(channel, str) or not channel:
                raise _ReplyError(f"{where}.channel must be a non-empty string")
            if not isinstance(chat_id, str) or not chat_id:
                raise _ReplyError(f"{where}.chat_id must be a non-empty string")
            if not isinstance(names, list) or not all(isinstance(p, str) and p for p in names):
                raise _ReplyError(f"{where}.projects must be a list of project names")
            if not isinstance(is_open, bool):
                raise _ReplyError(f"{where}.open must be a boolean")
            key = ThreadKey(channel, chat_id)
            for name in names:
                by_project.setdefault(name, set()).add(key)
            projects_of[key] = tuple(dict.fromkeys(names))
            if is_open:
                open_keys.add(key)
        return _Snapshot(
            loaded_at=now,
            ttl=float(ttl),
            projects=tuple(dict.fromkeys(projects)),
            project_open=frozenset(open_keys),
            by_project={name: frozenset(keys) for name, keys in by_project.items()},
            projects_of=projects_of,
        )

    # ----- reads -----

    def is_stale(self) -> bool:
        """True when no sync has ever succeeded, or the last one is past its ttl."""
        with self._lock:
            snap = self._snapshot
            return snap is None or snap.expired(self._clock())

    def project_open(self) -> frozenset[ThreadKey]:
        """Threads pm-assist opens via their project; empty while stale (fail closed)."""
        with self._lock:
            snap = self._snapshot
            if snap is None or snap.expired(self._clock()):
                self._warn_stale(snap)
                return frozenset()
            return snap.project_open

    def _warn_stale(self, snap: _Snapshot | None) -> None:
        """One warning per stale episode; the recovery logs the matching one."""
        if not self._stale_warned:
            if snap is None:
                log.warning("projects: no sync has succeeded yet; threads opened only via a project are closed")
            else:
                log.warning("projects: last successful sync is past its ttl (%.0f s);"
                            " threads opened only via a project are closed until the next sync", snap.ttl)
            self._stale_warned = True

    def projects_of(self, key: ThreadKey) -> tuple[str, ...]:
        """Projects this thread is registered to; empty when unknown."""
        with self._lock:
            snap = self._snapshot
            return snap.projects_of.get(key, ()) if snap else ()

    def threads_in(self, project: str) -> frozenset[ThreadKey]:
        """Threads registered to ``project`` (their openness is decided elsewhere)."""
        with self._lock:
            snap = self._snapshot
            return snap.by_project.get(project, frozenset()) if snap else frozenset()

    def known_projects(self) -> tuple[str, ...]:
        """Every enabled project pm-assist reported (registered or not)."""
        with self._lock:
            return self._snapshot.projects if self._snapshot else ()

    def status(self) -> ProjectSyncStatus:
        """The state of the mirror, for the CLI."""
        with self._lock:
            snap = self._snapshot
            if snap is None:
                return ProjectSyncStatus(
                    synced=False, stale=True, last_success=None, ttl=None, last_error=self._last_error
                )
            return ProjectSyncStatus(
                synced=True,
                stale=snap.expired(self._clock()),
                last_success=snap.loaded_at,
                ttl=snap.ttl,
                last_error=self._last_error,
                projects=snap.projects,
                registered=len(snap.projects_of),
                opened=len(snap.project_open),
            )
