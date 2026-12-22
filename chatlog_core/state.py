"""``StateStore``: the small, non-derived state of the service.

Kept in its own SQLite file (``CHATLOG_STATE_DB``) so the message index can be
deleted and rebuilt without losing it:

- ``exposure``: the whitelist of threads opened to AI clients (closed by default);
- ``audit_log``: who called which tool on which threads, never message text.

Personal access tokens used to live here too (``tokens`` table); they were
replaced by pm-assist personal keys (``pk_…``, checked by the business
service) — migration 2 drops the table.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from chatlog_core.model import ThreadKey
from chatlog_core.text import utc_now_iso
SCHEMA_VERSION = 2

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """CREATE TABLE exposure (
            channel     TEXT NOT NULL,
            external_id TEXT NOT NULL,
            exposed     INTEGER NOT NULL,
            note        TEXT NOT NULL DEFAULT '',
            updated_at  TEXT NOT NULL,
            updated_by  TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (channel, external_id)
        )""",
        """CREATE TABLE tokens (
            id           INTEGER PRIMARY KEY,
            token_hash   TEXT NOT NULL UNIQUE,
            subject      TEXT NOT NULL,
            label        TEXT NOT NULL DEFAULT '',
            chats        TEXT,
            scopes       TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            expires_at   INTEGER,
            revoked_at   TEXT,
            last_used_at INTEGER
        )""",
        """CREATE TABLE audit_log (
            id           INTEGER PRIMARY KEY,
            ts           INTEGER NOT NULL,
            subject      TEXT NOT NULL,
            client       TEXT NOT NULL DEFAULT '',
            action       TEXT NOT NULL,
            args         TEXT NOT NULL DEFAULT '{}',
            threads      TEXT NOT NULL DEFAULT '[]',
            result_count INTEGER NOT NULL DEFAULT 0,
            status       TEXT NOT NULL DEFAULT 'ok',
            duration_ms  INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX audit_by_ts ON audit_log(ts)",
    ),
    2: (
        # 个人令牌（clg_）已取消，改用 pm-assist 个人密钥（pk_，由业务服务核对）；线上没有发过令牌，直接删表
        "DROP TABLE IF EXISTS tokens",
    ),
}


@dataclass(frozen=True, slots=True)
class ExposureEntry:
    key: ThreadKey
    exposed: bool
    note: str
    updated_at: str
    updated_by: str


@dataclass(frozen=True, slots=True)
class AuditEntry:
    subject: str
    client: str
    action: str
    args: dict[str, object]
    threads: tuple[str, ...] = ()
    result_count: int = 0
    status: str = "ok"
    duration_ms: int = 0
    ts: int = 0


class StateStore:
    """SQLite-backed whitelist and audit log. Safe to share across threads."""

    def __init__(self, path: Path, *, busy_timeout_ms: int = 15_000) -> None:
        self.path = Path(path)
        self._busy_timeout_ms = busy_timeout_ms
        self._local = threading.local()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=self._busy_timeout_ms / 1000, isolation_level=None)
            conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
            conn.execute("PRAGMA journal_mode = WAL")
            self._local.conn = conn
        return conn

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _migrate(self) -> None:
        with self._write() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            current = int(row[0]) if row else 0
            if current > SCHEMA_VERSION:
                raise RuntimeError(f"{self.path} has schema {current}; this code knows up to {SCHEMA_VERSION}")
            for version in range(current + 1, SCHEMA_VERSION + 1):
                for statement in _MIGRATIONS[version]:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(version),),
                )

    # ----- exposure whitelist -----

    def exposed(self) -> frozenset[ThreadKey]:
        """Threads currently opened to AI clients (``ExposureRegistry``)."""
        rows = self._connect().execute("SELECT channel, external_id FROM exposure WHERE exposed = 1")
        return frozenset(ThreadKey(c, e) for c, e in rows)

    def closed(self) -> frozenset[ThreadKey]:
        """Threads switched off with ``expose off`` (the row stays); local off always wins."""
        rows = self._connect().execute("SELECT channel, external_id FROM exposure WHERE exposed = 0")
        return frozenset(ThreadKey(c, e) for c, e in rows)

    def exposure(self) -> list[ExposureEntry]:
        rows = self._connect().execute(
            "SELECT channel, external_id, exposed, note, updated_at, updated_by FROM exposure"
            " ORDER BY exposed DESC, updated_at DESC"
        )
        return [ExposureEntry(ThreadKey(r[0], r[1]), bool(r[2]), r[3], r[4], r[5]) for r in rows]

    def set_exposure(self, key: ThreadKey, exposed: bool, *, note: str | None = None, actor: str = "") -> None:
        """Open or close one thread; the row is kept so the change history stays visible."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO exposure (channel, external_id, exposed, note, updated_at, updated_by)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(channel, external_id) DO UPDATE SET"
                " exposed = excluded.exposed, note = COALESCE(?, exposure.note),"
                " updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                (key.channel, key.external_id, int(exposed), note or "", utc_now_iso(), actor, note),
            )

    # ----- audit -----

    def audit(self, entry: AuditEntry) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO audit_log (ts, subject, client, action, args, threads, result_count, status, duration_ms)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.ts or int(time.time() * 1000),
                    entry.subject,
                    entry.client,
                    entry.action,
                    json.dumps(entry.args, ensure_ascii=False, default=str),
                    json.dumps(list(entry.threads), ensure_ascii=False),
                    entry.result_count,
                    entry.status,
                    entry.duration_ms,
                ),
            )

    def recent_audit(self, limit: int = 50) -> list[AuditEntry]:
        rows = self._connect().execute(
            "SELECT subject, client, action, args, threads, result_count, status, duration_ms, ts"
            " FROM audit_log ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [
            AuditEntry(r[0], r[1], r[2], json.loads(r[3]), tuple(json.loads(r[4])), r[5], r[6], r[7], r[8])
            for r in rows
        ]

    def purge_audit(self, *, older_than_days: int) -> int:
        cutoff = int((time.time() - older_than_days * 86400) * 1000)
        with self._write() as conn:
            return conn.execute("DELETE FROM audit_log WHERE ts < ?", (cutoff,)).rowcount
