"""Wires the default components together from ``Settings``.

The CLI and the MCP server both start from ``Core.open()`` so they always use
the same source, store, whitelist and policy.
"""

from __future__ import annotations

from dataclasses import dataclass

from chatlog_core.access import WhitelistPolicy
from chatlog_core.directory import ChatloggerDirectory
from chatlog_core.indexer import Indexer
from chatlog_core.projects import ProjectLinks
from chatlog_core.settings import Settings
from chatlog_core.sources.feishu_md import FeishuMarkdownSource
from chatlog_core.state import StateStore
from chatlog_core.store.sqlite_store import SqliteMessageStore


@dataclass
class Core:
    """The assembled core: archive source, index, state and access policy."""

    settings: Settings
    source: FeishuMarkdownSource
    store: SqliteMessageStore
    state: StateStore
    directory: ChatloggerDirectory
    indexer: Indexer
    policy: WhitelistPolicy
    projects: ProjectLinks | None = None

    @classmethod
    def open(cls, settings: Settings | None = None) -> Core:
        settings = settings or Settings.from_env()
        source = FeishuMarkdownSource(settings.cache_dir, tz=settings.archive_tz)
        store = SqliteMessageStore(settings.index_db)
        state = StateStore(settings.state_db)
        directory = ChatloggerDirectory(settings.source_db, ttl=settings.directory_ttl)
        projects = (
            ProjectLinks(settings.projects_url, settings.key_check_secret or "",
                         store=store, directory=directory, exposure=state)
            if settings.projects_url
            else None
        )
        return cls(
            settings=settings,
            source=source,
            store=store,
            state=state,
            directory=directory,
            indexer=Indexer(source, store, directory),
            policy=WhitelistPolicy(directory, state, projects=projects),
            projects=projects,
        )

    def close(self) -> None:
        self.store.close()
        self.state.close()
