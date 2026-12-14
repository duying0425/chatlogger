"""``StateStore``: the small, non-derived state of the service.

Kept in its own SQLite file (``CHATLOG_STATE_DB``) so the message index can be
deleted and rebuilt without losing it:

- ``exposure``: the whitelist of threads opened to AI clients (closed by default);
- ``tokens``: personal access tokens, stored as SHA-256 hashes only;
- ``audit_log``: who called which tool on which threads, never message text.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from chatlog_core.access import SCOPE_READ
from chatlog_core.model import ThreadKey
from chatlog_core.text import utc_now_iso

SCHEMA_VERSION = 1
TOKEN_PREFIX = "clg_"
"""Personal tokens start with this, so verifiers can tell them from JWTs."""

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
}


@dataclass(frozen=True, slots=True)
class ExposureEntry:
    key: ThreadKey
    exposed: bool
    note: str
    updated_at: str
    updated_by: str


@dataclass(frozen=True, slots=True)
class TokenRecord:
    """A personal access token (the secret itself is never stored)."""

    id: int
    subject: str
    label: str
    chats: frozenset[ThreadKey] | None
    scopes: frozenset[str]
    created_at: str
    expires_at: int | None
    """Epoch seconds, or ``None`` for no expiry."""
    revoked_at: str | None
    last_used_at: int | None

    def active(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.revoked_at is None and (self.expires_at is None or self.expires_at > now)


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


def hash_token(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class StateStore:
    """SQLite-backed whitelist, tokens and audit log. Safe to share across threads."""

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

    # ----- personal tokens -----

    def create_token(
        self,
        subject: str,
        *,
        label: str = "",
        chats: Iterable[ThreadKey] | None = None,
        scopes: Iterable[str] = (SCOPE_READ,),
        expires_at: int | None = None,
    ) -> tuple[TokenRecord, str]:
        """Create a token; returns the record and the secret, which is shown once and never stored."""
        secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
        chats_json = None if chats is None else json.dumps(sorted(str(k) for k in chats))
        with self._write() as conn:
            token_id = conn.execute(
                "INSERT INTO tokens (token_hash, subject, label, chats, scopes, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (hash_token(secret), subject, label, chats_json, json.dumps(sorted(set(scopes))), utc_now_iso(), expires_at),
            ).lastrowid
        record = self.get_token(int(token_id))
        assert record is not None
        return record, secret

    def get_token(self, token_id: int) -> TokenRecord | None:
        row = self._connect().execute(f"SELECT {_TOKEN_COLUMNS} FROM tokens WHERE id = ?", (token_id,)).fetchone()
        return _token(row) if row else None

    def verify_token(self, secret: str, *, touch_interval: int = 60) -> TokenRecord | None:
        """The active token matching ``secret``, or ``None``. Records when it was last used."""
        if not secret.startswith(TOKEN_PREFIX):
            return None
        row = self._connect().execute(
            f"SELECT {_TOKEN_COLUMNS} FROM tokens WHERE token_hash = ?", (hash_token(secret),)
        ).fetchone()
        if row is None:
            return None
        record = _token(row)
        if not record.active():
            return None
        now = int(time.time())
        if record.last_used_at is None or now - record.last_used_at >= touch_interval:
            with self._write() as conn:
                conn.execute("UPDATE tokens SET last_used_at = ? WHERE id = ?", (now, record.id))
            record = replace(record, last_used_at=now)
        return record

    def tokens(self, *, include_inactive: bool = False) -> list[TokenRecord]:
        records = [_token(r) for r in self._connect().execute(f"SELECT {_TOKEN_COLUMNS} FROM tokens ORDER BY id")]
        return records if include_inactive else [r for r in records if r.active()]

    def revoke_token(self, token_id: int) -> bool:
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (utc_now_iso(), token_id)
            )
            return cur.rowcount == 1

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


_TOKEN_COLUMNS = "id, subject, label, chats, scopes, created_at, expires_at, revoked_at, last_used_at"


def _token(row: tuple[object, ...]) -> TokenRecord:
    chats = row[3]
    return TokenRecord(
        id=int(row[0]),  # type: ignore[arg-type]
        subject=str(row[1]),
        label=str(row[2]),
        chats=None if chats is None else frozenset(ThreadKey.parse(v) for v in json.loads(str(chats))),
        scopes=frozenset(json.loads(str(row[4]))),
        created_at=str(row[5]),
        expires_at=row[6],  # type: ignore[arg-type]
        revoked_at=row[7],  # type: ignore[arg-type]
        last_used_at=row[8],  # type: ignore[arg-type]
    )
