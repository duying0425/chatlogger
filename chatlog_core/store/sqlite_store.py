"""``SqliteMessageStore``: the message index in one SQLite file (WAL, FTS5 trigram).

Every read statement starts from the ``scope`` CTE built by ``_scope_cte``,
so the thread whitelist is part of the SQL and cannot be skipped by a caller.
The file is derived from the archive: delete it and run ``index --rebuild``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from chatlog_core.model import (
    STATUS_DISSOLVED,
    STATUS_NORMAL,
    Attachment,
    ChatMessage,
    DocRef,
    StoredDoc,
    StoredMessage,
    ThreadInfo,
    ThreadKey,
)
from chatlog_core.sources.base import ReadBatch
from chatlog_core.store.base import (
    ApplyResult,
    MessageFilter,
    Position,
    SenderCount,
    StoreStats,
    ThreadScope,
    ThreadState,
)
from chatlog_core.text import fts_phrase, like_pattern, markdown_to_text, utc_now_iso

SCHEMA_VERSION = 1

_MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE threads (
        id            INTEGER PRIMARY KEY,
        channel       TEXT NOT NULL,
        external_id   TEXT NOT NULL,
        name          TEXT NOT NULL DEFAULT '',
        alt_names     TEXT NOT NULL DEFAULT '[]',
        kind          TEXT NOT NULL DEFAULT 'group',
        status        TEXT NOT NULL DEFAULT 'normal',
        source        TEXT NOT NULL DEFAULT '',
        source_ref    TEXT NOT NULL DEFAULT '',
        fingerprint   TEXT,
        cursor        TEXT,
        message_count INTEGER NOT NULL DEFAULT 0,
        first_ts      INTEGER,
        last_ts       INTEGER,
        max_seq       INTEGER,
        indexed_at    TEXT,
        rebuilt_at    TEXT,
        UNIQUE (channel, external_id)
    );

    CREATE TABLE messages (
        id          INTEGER PRIMARY KEY,
        thread_id   INTEGER NOT NULL REFERENCES threads(id),
        msg_id      TEXT NOT NULL,
        seq         INTEGER,
        ordinal     INTEGER NOT NULL,
        ts          INTEGER NOT NULL,
        sender_name TEXT NOT NULL DEFAULT '',
        sender_id   TEXT,
        kind        TEXT NOT NULL DEFAULT 'text',
        body_md     TEXT NOT NULL,
        body_text   TEXT NOT NULL,
        attachments TEXT NOT NULL DEFAULT '[]',
        doc_refs    TEXT NOT NULL DEFAULT '[]',
        version     INTEGER NOT NULL DEFAULT 1,
        UNIQUE (thread_id, msg_id)
    );
    CREATE INDEX messages_by_time ON messages(thread_id, ts, ordinal);
    CREATE INDEX messages_by_seq ON messages(thread_id, seq);
    CREATE INDEX messages_by_ts ON messages(ts);

    CREATE VIRTUAL TABLE messages_fts USING fts5(
        body_text, sender_name, content='messages', content_rowid='id', tokenize='trigram'
    );
    CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, body_text, sender_name) VALUES (new.id, new.body_text, new.sender_name);
    END;
    CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, body_text, sender_name)
        VALUES ('delete', old.id, old.body_text, old.sender_name);
    END;
    CREATE TRIGGER messages_au AFTER UPDATE OF body_text, sender_name ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, body_text, sender_name)
        VALUES ('delete', old.id, old.body_text, old.sender_name);
        INSERT INTO messages_fts(rowid, body_text, sender_name) VALUES (new.id, new.body_text, new.sender_name);
    END;

    CREATE TABLE docs (
        id        INTEGER PRIMARY KEY,
        thread_id INTEGER NOT NULL REFERENCES threads(id),
        token     TEXT NOT NULL,
        title     TEXT NOT NULL DEFAULT '',
        ref       TEXT NOT NULL,
        url       TEXT,
        size      INTEGER NOT NULL DEFAULT 0,
        mtime     INTEGER NOT NULL DEFAULT 0,
        version   TEXT NOT NULL,
        body_md   TEXT NOT NULL,
        body_text TEXT NOT NULL,
        UNIQUE (thread_id, token)
    );
    CREATE INDEX docs_by_token ON docs(token);
    CREATE VIRTUAL TABLE docs_fts USING fts5(
        title, body_text, content='docs', content_rowid='id', tokenize='trigram'
    );
    CREATE TRIGGER docs_ai AFTER INSERT ON docs BEGIN
        INSERT INTO docs_fts(rowid, title, body_text) VALUES (new.id, new.title, new.body_text);
    END;
    CREATE TRIGGER docs_ad AFTER DELETE ON docs BEGIN
        INSERT INTO docs_fts(docs_fts, rowid, title, body_text) VALUES ('delete', old.id, old.title, old.body_text);
    END;
    CREATE TRIGGER docs_au AFTER UPDATE OF title, body_text ON docs BEGIN
        INSERT INTO docs_fts(docs_fts, rowid, title, body_text) VALUES ('delete', old.id, old.title, old.body_text);
        INSERT INTO docs_fts(rowid, title, body_text) VALUES (new.id, new.title, new.body_text);
    END;
    """,
}

_MESSAGE_COLUMNS = (
    "m.id, t.channel, t.external_id, m.msg_id, m.ts, m.sender_name, m.body_md, m.body_text, m.kind,"
    " m.seq, m.sender_id, m.ordinal, m.attachments, m.doc_refs, m.version"
)
_THREAD_COLUMNS = (
    "t.channel, t.external_id, t.name, t.alt_names, t.kind, t.status, t.message_count, t.first_ts,"
    " t.last_ts, t.max_seq, (SELECT count(*) FROM docs d WHERE d.thread_id = t.id), t.indexed_at"
)


class SchemaError(RuntimeError):
    """The index file was written by a newer version of this code."""


def _canonical(cursor: Mapping[str, Any] | None) -> str | None:
    return None if cursor is None else json.dumps(cursor, sort_keys=True, ensure_ascii=False)


def _attachments_json(items: Iterable[Attachment]) -> str:
    return json.dumps([asdict(a) for a in items], ensure_ascii=False)


def _doc_refs_json(items: Iterable[DocRef]) -> str:
    return json.dumps([asdict(d) for d in items], ensure_ascii=False)


def _load_attachments(raw: str) -> tuple[Attachment, ...]:
    return tuple(Attachment(**item) for item in json.loads(raw or "[]"))


def _load_doc_refs(raw: str) -> tuple[DocRef, ...]:
    return tuple(DocRef(**item) for item in json.loads(raw or "[]"))


def _row_message(row: sqlite3.Row | tuple[Any, ...]) -> StoredMessage:
    return StoredMessage(
        row_id=row[0],
        thread=ThreadKey(row[1], row[2]),
        msg_id=row[3],
        ts=row[4],
        sender_name=row[5],
        text_md=row[6],
        text=row[7],
        kind=row[8],
        seq=row[9],
        sender_id=row[10],
        ordinal=row[11],
        attachments=_load_attachments(row[12]),
        doc_refs=_load_doc_refs(row[13]),
        version=row[14],
    )


def _row_thread(row: sqlite3.Row | tuple[Any, ...]) -> ThreadInfo:
    return ThreadInfo(
        key=ThreadKey(row[0], row[1]),
        name=row[2],
        alt_names=tuple(json.loads(row[3] or "[]")),
        kind=row[4],
        status=row[5],
        message_count=row[6],
        first_ts=row[7],
        last_ts=row[8],
        max_seq=row[9],
        doc_count=row[10],
        indexed_at=row[11],
    )


def _scope_cte(scope: ThreadScope, only: ThreadKey | None = None) -> tuple[str, list[Any]]:
    """``WITH scope(id) AS (...)`` selecting the thread row ids a query may touch."""
    where: list[str] = []
    params: list[Any] = []
    if scope.keys is not None:
        where.append(
            "(t.channel, t.external_id) IN "
            "(SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?))"
        )
        params.append(json.dumps(sorted([k.channel, k.external_id] for k in scope.keys)))
    if not scope.include_dissolved:
        where.append("t.status != ?")
        params.append(STATUS_DISSOLVED)
    if only is not None:
        where.append("t.channel = ? AND t.external_id = ?")
        params.extend([only.channel, only.external_id])
    clause = " AND ".join(where) if where else "1"
    return f"WITH scope(id) AS (SELECT t.id FROM threads t WHERE {clause}) ", params


def _filter_sql(flt: MessageFilter) -> tuple[list[str], list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if flt.since is not None:
        where.append("m.ts >= ?")
        params.append(flt.since)
    if flt.until is not None:
        where.append("m.ts < ?")
        params.append(flt.until)
    if flt.sender:
        where.append("(m.sender_name LIKE ? ESCAPE '\\' OR m.sender_id = ?)")
        params.extend([like_pattern(flt.sender), flt.sender])
    if flt.kinds:
        where.append("m.kind IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(sorted(flt.kinds)))
    return where, params


class SqliteMessageStore:
    """SQLite implementation of ``MessageStore``. Safe to share across threads."""

    min_fts_chars = 3

    def __init__(self, path: Path, *, busy_timeout_ms: int = 15_000) -> None:
        self.path = Path(path)
        self._busy_timeout_ms = busy_timeout_ms
        self._local = threading.local()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    # ----- connections -----

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=self._busy_timeout_ms / 1000, isolation_level=None)
            conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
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
        """Close this thread's connection (others close when their threads end)."""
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
                raise SchemaError(
                    f"{self.path} has schema {current}, this code knows up to {SCHEMA_VERSION}; "
                    "upgrade the code or delete the index and rebuild it"
                )
            for version in range(current + 1, SCHEMA_VERSION + 1):
                for statement in _split_script(_MIGRATIONS[version]):
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(version),),
                )

    # ----- write side -----

    def thread_state(self, key: ThreadKey) -> ThreadState | None:
        row = self._connect().execute(
            "SELECT source, fingerprint, cursor FROM threads WHERE channel = ? AND external_id = ?",
            (key.channel, key.external_id),
        ).fetchone()
        if row is None or row[2] is None:
            return None
        return ThreadState(source=row[0], fingerprint=row[1] or "", cursor=json.loads(row[2]))

    def apply(
        self,
        batch: ReadBatch,
        *,
        source: str,
        fingerprint: str,
        doc_texts: Mapping[str, str],
        expected_cursor: Mapping[str, Any] | None,
    ) -> ApplyResult:
        key = batch.thread.key
        with self._write() as conn:
            row = conn.execute(
                "SELECT id, cursor FROM threads WHERE channel = ? AND external_id = ?",
                (key.channel, key.external_id),
            ).fetchone()
            if (row[1] if row else None) != _canonical(expected_cursor):
                return ApplyResult(applied=False)
            if row is None:
                thread_id = conn.execute(
                    "INSERT INTO threads (channel, external_id, name, kind, source, source_ref) VALUES (?, ?, ?, ?, ?, ?)",
                    (key.channel, key.external_id, batch.thread.name, batch.thread.kind, source, batch.thread.source_ref),
                ).lastrowid
            else:
                thread_id = row[0]
                conn.execute(
                    "UPDATE threads SET name = ?, kind = ?, source = ?, source_ref = ? WHERE id = ?",
                    (batch.thread.name, batch.thread.kind, source, batch.thread.source_ref, thread_id),
                )
            result = ApplyResult(applied=True)
            if batch.reset and batch.complete:
                # A full read that saw the whole file: whatever it did not see is gone.
                # (A full read of a file still being written only adds and updates.)
                present = {m.msg_id for m in batch.messages}
                stale = [
                    mid
                    for (mid,) in conn.execute("SELECT msg_id FROM messages WHERE thread_id = ?", (thread_id,))
                    if mid not in present
                ]
                for mid in stale:
                    conn.execute("DELETE FROM messages WHERE thread_id = ? AND msg_id = ?", (thread_id, mid))
                result.removed = len(stale)
            for message in batch.messages:
                added, updated = self._upsert_message(conn, thread_id, message)
                result.added += added
                result.updated += updated
            result.docs_changed, result.docs_removed = self._sync_docs(conn, thread_id, batch, doc_texts)
            self._refresh_stats(conn, thread_id)
            now = utc_now_iso()
            conn.execute(
                "UPDATE threads SET fingerprint = ?, cursor = ?, indexed_at = ?,"
                " rebuilt_at = CASE WHEN ? THEN ? ELSE rebuilt_at END WHERE id = ?",
                (fingerprint, _canonical(batch.cursor), now, batch.reset, now, thread_id),
            )
            return result

    @staticmethod
    def _upsert_message(conn: sqlite3.Connection, thread_id: int, m: ChatMessage) -> tuple[int, int]:
        values = (
            m.seq, m.ordinal, m.ts, m.sender_name, m.sender_id, m.kind, m.text_md, m.text,
            _attachments_json(m.attachments), _doc_refs_json(m.doc_refs),
        )
        cur = conn.execute(
            "INSERT OR IGNORE INTO messages (thread_id, msg_id, seq, ordinal, ts, sender_name, sender_id, kind,"
            " body_md, body_text, attachments, doc_refs) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (thread_id, m.msg_id, *values),
        )
        if cur.rowcount == 1:
            return 1, 0
        cur = conn.execute(
            "UPDATE messages SET seq = ?, ordinal = ?, ts = ?, sender_name = ?, sender_id = ?, kind = ?,"
            " version = version + (body_md IS NOT ?), body_md = ?, body_text = ?, attachments = ?, doc_refs = ?"
            " WHERE thread_id = ? AND msg_id = ? AND (seq IS NOT ? OR ordinal IS NOT ? OR ts IS NOT ?"
            " OR sender_name IS NOT ? OR sender_id IS NOT ? OR kind IS NOT ? OR body_md IS NOT ?"
            " OR attachments IS NOT ? OR doc_refs IS NOT ?)",
            (
                m.seq, m.ordinal, m.ts, m.sender_name, m.sender_id, m.kind, m.text_md, m.text_md, m.text,
                values[8], values[9], thread_id, m.msg_id, *values[:7], values[8], values[9],
            ),
        )
        return 0, cur.rowcount

    @staticmethod
    def _sync_docs(
        conn: sqlite3.Connection, thread_id: int, batch: ReadBatch, doc_texts: Mapping[str, str]
    ) -> tuple[int, int]:
        present = {d.token: d for d in batch.docs}
        stored = {
            token: version
            for token, version in conn.execute("SELECT token, version FROM docs WHERE thread_id = ?", (thread_id,))
        }
        removed = [token for token in stored if token not in present]
        for token in removed:
            conn.execute("DELETE FROM docs WHERE thread_id = ? AND token = ?", (thread_id, token))
        changed = 0
        for token, info in present.items():
            if stored.get(token) == info.version or token not in doc_texts:
                continue
            text = doc_texts[token]
            conn.execute(
                "INSERT INTO docs (thread_id, token, title, ref, size, mtime, version, body_md, body_text)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(thread_id, token) DO UPDATE SET"
                " title = excluded.title, ref = excluded.ref, size = excluded.size, mtime = excluded.mtime,"
                " version = excluded.version, body_md = excluded.body_md, body_text = excluded.body_text",
                (thread_id, token, info.title, info.ref, info.size, info.mtime, info.version, text, markdown_to_text(text)),
            )
            changed += 1
        for message in batch.messages:
            for ref in message.doc_refs:
                if ref.url:
                    conn.execute(
                        "UPDATE docs SET url = ? WHERE thread_id = ? AND token = ? AND url IS NULL",
                        (ref.url, thread_id, ref.token),
                    )
        return changed, len(removed)

    @staticmethod
    def _refresh_stats(conn: sqlite3.Connection, thread_id: int) -> None:
        conn.execute(
            "UPDATE threads SET (message_count, first_ts, last_ts, max_seq) ="
            " (SELECT count(*), min(ts), max(ts), max(seq) FROM messages WHERE thread_id = ?) WHERE id = ?",
            (thread_id, thread_id),
        )

    def doc_versions(self, key: ThreadKey) -> dict[str, str]:
        rows = self._connect().execute(
            "SELECT d.token, d.version FROM docs d JOIN threads t ON t.id = d.thread_id"
            " WHERE t.channel = ? AND t.external_id = ?",
            (key.channel, key.external_id),
        )
        return dict(rows.fetchall())

    def set_thread_meta(self, key: ThreadKey, *, alt_names: Iterable[str], status: str) -> None:
        names = json.dumps(sorted({n for n in alt_names if n}), ensure_ascii=False)
        with self._write() as conn:
            conn.execute(
                "UPDATE threads SET alt_names = ?, status = ? WHERE channel = ? AND external_id = ?",
                (names, status or STATUS_NORMAL, key.channel, key.external_id),
            )

    def remove_thread(self, key: ThreadKey) -> None:
        with self._write() as conn:
            row = conn.execute(
                "SELECT id FROM threads WHERE channel = ? AND external_id = ?", (key.channel, key.external_id)
            ).fetchone()
            if row is None:
                return
            conn.execute("DELETE FROM messages WHERE thread_id = ?", (row[0],))
            conn.execute("DELETE FROM docs WHERE thread_id = ?", (row[0],))
            conn.execute("DELETE FROM threads WHERE id = ?", (row[0],))

    def thread_keys(self) -> set[ThreadKey]:
        rows = self._connect().execute("SELECT channel, external_id FROM threads")
        return {ThreadKey(c, e) for c, e in rows}

    # ----- read side -----

    def list_threads(
        self,
        scope: ThreadScope,
        *,
        name_query: str | None = None,
        active_since: int | None = None,
        limit: int | None = None,
    ) -> list[ThreadInfo]:
        cte, params = _scope_cte(scope)
        where = ["t.id IN (SELECT id FROM scope)"]
        if name_query:
            pattern = like_pattern(name_query)
            where.append(
                "(t.name LIKE ? ESCAPE '\\' OR t.alt_names LIKE ? ESCAPE '\\' OR t.external_id LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])
        if active_since is not None:
            where.append("t.last_ts >= ?")
            params.append(active_since)
        sql = (
            f"{cte}SELECT {_THREAD_COLUMNS} FROM threads t WHERE {' AND '.join(where)}"
            " ORDER BY t.last_ts IS NULL, t.last_ts DESC, t.name"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_row_thread(r) for r in self._connect().execute(sql, params)]

    def get_thread(self, scope: ThreadScope, key: ThreadKey) -> ThreadInfo | None:
        cte, params = _scope_cte(scope, key)
        row = self._connect().execute(
            f"{cte}SELECT {_THREAD_COLUMNS} FROM threads t WHERE t.id IN (SELECT id FROM scope)", params
        ).fetchone()
        return _row_thread(row) if row else None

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
        cte, params = _scope_cte(scope, flt.thread)
        where = ["m.thread_id IN (SELECT id FROM scope)"]
        long_terms = [t for t in terms if len(t) >= self.min_fts_chars]
        short_terms = [t for t in terms if len(t) < self.min_fts_chars]
        if long_terms:
            where.append("m.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)")
            params.append(" AND ".join(fts_phrase(t) for t in long_terms))
        for term in short_terms:
            where.append("(m.body_text LIKE ? ESCAPE '\\' OR m.sender_name LIKE ? ESCAPE '\\')")
            params.extend([like_pattern(term)] * 2)
        return self._ordered_messages(cte, params, where, flt, limit=limit, after=after, newest_first=newest_first)

    def messages(
        self,
        scope: ThreadScope,
        flt: MessageFilter,
        *,
        limit: int,
        after: Position | None = None,
        newest_first: bool = False,
        from_seq: int | None = None,
    ) -> list[StoredMessage]:
        cte, params = _scope_cte(scope, flt.thread)
        where = ["m.thread_id IN (SELECT id FROM scope)"]
        if from_seq is not None:
            extra, extra_params = _filter_sql(flt)
            where += ["m.seq >= ?", *extra]
            params += [from_seq, *extra_params]
            sql = (
                f"{cte}SELECT {_MESSAGE_COLUMNS} FROM messages m JOIN threads t ON t.id = m.thread_id"
                f" WHERE {' AND '.join(where)} ORDER BY m.seq, m.id LIMIT ?"
            )
            return [_row_message(r) for r in self._connect().execute(sql, [*params, limit])]
        return self._ordered_messages(cte, params, where, flt, limit=limit, after=after, newest_first=newest_first)

    def _ordered_messages(
        self,
        cte: str,
        params: list[Any],
        where: list[str],
        flt: MessageFilter,
        *,
        limit: int,
        after: Position | None,
        newest_first: bool,
    ) -> list[StoredMessage]:
        extra, extra_params = _filter_sql(flt)
        where = [*where, *extra]
        params = [*params, *extra_params]
        if after is not None:
            where.append(f"(m.ts, m.ordinal, m.id) {'<' if newest_first else '>'} (?, ?, ?)")
            params.extend([after.ts, after.ordinal, after.row_id])
        order = "DESC" if newest_first else "ASC"
        sql = (
            f"{cte}SELECT {_MESSAGE_COLUMNS} FROM messages m JOIN threads t ON t.id = m.thread_id"
            f" WHERE {' AND '.join(where)} ORDER BY m.ts {order}, m.ordinal {order}, m.id {order} LIMIT ?"
        )
        return [_row_message(r) for r in self._connect().execute(sql, [*params, limit])]

    def message(self, scope: ThreadScope, key: ThreadKey, msg_id: str) -> StoredMessage | None:
        cte, params = _scope_cte(scope, key)
        row = self._connect().execute(
            f"{cte}SELECT {_MESSAGE_COLUMNS} FROM messages m JOIN threads t ON t.id = m.thread_id"
            " WHERE m.thread_id IN (SELECT id FROM scope) AND m.msg_id = ?",
            [*params, msg_id],
        ).fetchone()
        return _row_message(row) if row else None

    def neighbors(
        self, scope: ThreadScope, message: StoredMessage, *, before: int, after: int
    ) -> tuple[list[StoredMessage], list[StoredMessage]]:
        flt = MessageFilter(thread=message.thread)
        pos = Position.of(message)
        earlier = self.messages(scope, flt, limit=before, after=pos, newest_first=True) if before > 0 else []
        later = self.messages(scope, flt, limit=after, after=pos, newest_first=False) if after > 0 else []
        return list(reversed(earlier)), later

    def sender_counts(self, scope: ThreadScope, flt: MessageFilter, *, limit: int) -> list[SenderCount]:
        cte, params = _scope_cte(scope, flt.thread)
        extra, extra_params = _filter_sql(flt)
        where = ["m.thread_id IN (SELECT id FROM scope)", *extra]
        rows = self._connect().execute(
            f"{cte}SELECT m.sender_name, count(*) AS n FROM messages m WHERE {' AND '.join(where)}"
            " GROUP BY m.sender_name ORDER BY n DESC, m.sender_name LIMIT ?",
            [*params, *extra_params, limit],
        )
        return [SenderCount(name or "（未知）", n) for name, n in rows]

    def docs(self, scope: ThreadScope, key: ThreadKey) -> list[StoredDoc]:
        cte, params = _scope_cte(scope, key)
        rows = self._connect().execute(
            f"{cte}SELECT t.channel, t.external_id, d.token, d.title, d.ref, d.mtime, d.size, d.url"
            " FROM docs d JOIN threads t ON t.id = d.thread_id WHERE d.thread_id IN (SELECT id FROM scope)"
            " ORDER BY d.mtime DESC",
            params,
        )
        return [StoredDoc(ThreadKey(r[0], r[1]), r[2], r[3], r[4], r[5], r[6], "", r[7]) for r in rows]

    def get_doc(self, scope: ThreadScope, token: str) -> StoredDoc | None:
        cte, params = _scope_cte(scope)
        row = self._connect().execute(
            f"{cte}SELECT t.channel, t.external_id, d.token, d.title, d.ref, d.mtime, d.size, d.body_md, d.url"
            " FROM docs d JOIN threads t ON t.id = d.thread_id"
            " WHERE d.thread_id IN (SELECT id FROM scope) AND d.token = ? ORDER BY d.mtime DESC LIMIT 1",
            [*params, token],
        ).fetchone()
        if row is None:
            return None
        return StoredDoc(ThreadKey(row[0], row[1]), row[2], row[3], row[4], row[5], row[6], row[7], row[8])

    def search_docs(self, scope: ThreadScope, terms: tuple[str, ...], *, limit: int) -> list[StoredDoc]:
        if not terms:
            return []
        cte, params = _scope_cte(scope)
        where = ["d.thread_id IN (SELECT id FROM scope)"]
        long_terms = [t for t in terms if len(t) >= self.min_fts_chars]
        if long_terms:
            where.append("d.id IN (SELECT rowid FROM docs_fts WHERE docs_fts MATCH ?)")
            params.append(" AND ".join(fts_phrase(t) for t in long_terms))
        for term in (t for t in terms if len(t) < self.min_fts_chars):
            where.append("(d.title LIKE ? ESCAPE '\\' OR d.body_text LIKE ? ESCAPE '\\')")
            params.extend([like_pattern(term)] * 2)
        rows = self._connect().execute(
            f"{cte}SELECT t.channel, t.external_id, d.token, d.title, d.ref, d.mtime, d.size, d.body_text, d.url"
            f" FROM docs d JOIN threads t ON t.id = d.thread_id WHERE {' AND '.join(where)}"
            " ORDER BY d.mtime DESC LIMIT ?",
            [*params, limit],
        )
        return [StoredDoc(ThreadKey(r[0], r[1]), r[2], r[3], r[4], r[5], r[6], r[7], r[8]) for r in rows]

    def stats(self) -> StoreStats:
        conn = self._connect()
        threads = self.list_threads(ThreadScope.everything())
        return StoreStats(
            threads=len(threads),
            messages=conn.execute("SELECT count(*) FROM messages").fetchone()[0],
            docs=conn.execute("SELECT count(*) FROM docs").fetchone()[0],
            by_thread=[(t, t.message_count) for t in threads],
        )


def _split_script(script: str) -> list[str]:
    """Split a migration script into statements (triggers contain inner semicolons)."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in script.strip().splitlines():
        buffer.append(line)
        candidate = "\n".join(buffer).strip()
        if candidate and sqlite3.complete_statement(candidate):
            statements.append(candidate)
            buffer = []
    if "\n".join(buffer).strip():
        raise ValueError("incomplete statement in migration script")
    return statements
