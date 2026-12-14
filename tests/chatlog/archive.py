"""Test helpers: build chatlogger-style archives and a chatlogger.db in a temp dir.

The block format mirrors ``local_cache.format_message_to_markdown``;
``test_source_contract.py`` checks it against the real writer.
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"

FIXTURE_CHAT = "oc_f1a2b3c4d5e6"
FIXTURE_DIR = "星河测试群_oc_f1a2b3c4d5e6"


def copy_fixture(cache_dir: Path) -> Path:
    """Copy the sample archive into ``cache_dir``; returns the chat directory."""
    target = cache_dir / FIXTURE_DIR
    shutil.copytree(FIXTURES / "archive" / FIXTURE_DIR, target)
    return target


def block(pos: int, msg_id: str, speaker: str, ts: str, body: str, *, system: bool = False) -> str:
    """One message block exactly as chatlogger appends it (including the trailing newline)."""
    meta = f"<!-- msg_pos:{pos} msg_id:{msg_id} -->\n" if pos else ""
    if system:
        text = f"{meta}*系统消息 · {ts}*\n\n{body}\n\n---\n"
    else:
        text = f"{meta}**{speaker}** &nbsp; `{ts}`\n\n{body}\n\n---\n"
    return text + "\n"


def header(name: str, chat_id: str) -> str:
    return (
        f"# {name} - 聊天记录归档\n\n"
        f"> - **群聊名称**: {name}\n"
        f"> - **群聊 ID**: `{chat_id}`\n"
        f"> - **初次归档时间**: 2026-11-01 09:00:00\n\n"
        f"---\n\n"
    )


@dataclass
class Chat:
    """A chat archive under construction."""

    cache_dir: Path
    chat_id: str
    name: str

    @property
    def dir(self) -> Path:
        return self.cache_dir / f"{self.name}_{self.chat_id}"

    @property
    def md(self) -> Path:
        return self.dir / f"{self.name}.md"

    def create(self) -> Chat:
        (self.dir / "assets").mkdir(parents=True, exist_ok=True)
        self.md.write_text(header(self.name, self.chat_id), encoding="utf-8", newline="\n")
        return self

    def append(self, *blocks: str) -> None:
        with self.md.open("a", encoding="utf-8", newline="\n") as handle:
            for text in blocks:
                handle.write(text)

    def append_raw(self, text: str) -> None:
        with self.md.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def rewrite(self, old: str, new: str) -> None:
        """Rewrite the whole file in place, like ``heal_markdown_speakers`` does."""
        content = self.md.read_text(encoding="utf-8")
        assert old in content
        self.md.write_text(content.replace(old, new), encoding="utf-8", newline="\n")

    def rename(self, new_name: str) -> None:
        """Rename directory, file and header, like ``rename_chat_cache`` does."""
        new_dir = self.cache_dir / f"{new_name}_{self.chat_id}"
        self.dir.rename(new_dir)
        old_md = new_dir / f"{self.name}.md"
        new_md = new_dir / f"{new_name}.md"
        old_md.rename(new_md)
        content = new_md.read_text(encoding="utf-8")
        content = content.replace(f"# {self.name} - 聊天记录归档", f"# {new_name} - 聊天记录归档", 1)
        content = content.replace(f"**群聊名称**: {self.name}", f"**群聊名称**: {new_name}", 1)
        new_md.write_text(content, encoding="utf-8", newline="\n")
        self.name = new_name

    def add_doc(self, title: str, token: str, text: str) -> None:
        docs = self.dir / "assets" / "docs"
        docs.mkdir(parents=True, exist_ok=True)
        (docs / f"{title}_{token}.md").write_text(text, encoding="utf-8", newline="\n")


def make_chatlogger_db(path: Path, rows: list[tuple[str, str, str, str | None, str]]) -> Path:
    """A minimal chatlogger.db with ``(open_id, user_name, chat_id, chat_name, chat_status)`` rows.

    The users table includes token columns so tests can check they are never read.
    """
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, open_id TEXT UNIQUE NOT NULL, name TEXT,
            access_token TEXT, refresh_token TEXT, token_expires_at REAL, refresh_expires_at REAL);
        CREATE TABLE chats (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_id TEXT NOT NULL,
            chat_name TEXT, base_token TEXT, table_id TEXT, base_url TEXT, last_synced_position INTEGER DEFAULT 0,
            record_count INTEGER DEFAULT 0, local_cache INTEGER DEFAULT 0, feishu_name TEXT,
            chat_status TEXT DEFAULT 'normal', UNIQUE(user_id, chat_id));
        """
    )
    for open_id, user_name, chat_id, chat_name, status in rows:
        conn.execute(
            "INSERT OR IGNORE INTO users (open_id, name, access_token, refresh_token) VALUES (?, ?, 'SECRET-AT', 'SECRET-RT')",
            (open_id, user_name),
        )
        user_id = conn.execute("SELECT id FROM users WHERE open_id = ?", (open_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO chats (user_id, chat_id, chat_name, feishu_name, chat_status) VALUES (?, ?, ?, ?, ?)",
            (user_id, chat_id, chat_name, chat_name, status),
        )
    conn.commit()
    conn.close()
    return path
