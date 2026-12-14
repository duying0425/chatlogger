"""``Indexer``: copies what a ``ChatSource`` holds into a ``MessageStore``.

Each thread is handled on its own: a failure in one archive is reported and
the others continue. A thread whose fingerprint has not changed is skipped
without reading it. The source decides between an incremental read and a full
re-read; the store makes either idempotent.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection
from dataclasses import dataclass

from chatlog_core.directory import ThreadMetaProvider
from chatlog_core.model import STATUS_NORMAL, IndexStats, ThreadKey
from chatlog_core.sources.base import ChatSource, SourceThread
from chatlog_core.store.base import MessageStore, ThreadScope

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ThreadSelector:
    """Matches threads by external id, ``channel:id`` key or exact name."""

    values: frozenset[str]

    def matches(self, item: SourceThread) -> bool:
        key = item.thread.key
        return bool({key.external_id, str(key), item.thread.name} & self.values)


class Indexer:
    """Brings a store up to date with a source."""

    def __init__(self, source: ChatSource, store: MessageStore, meta: ThreadMetaProvider | None = None) -> None:
        self.source = source
        self.store = store
        self.meta = meta

    def update(self, *, only: Collection[str] | None = None, rebuild: bool = False) -> IndexStats:
        """Index new and changed threads.

        ``only`` restricts the run to some threads (ids, keys or names) and
        then never removes anything; ``rebuild`` re-reads threads in full even
        when they look unchanged.
        """
        started = time.monotonic()
        stats = IndexStats()
        selector = ThreadSelector(frozenset(only)) if only else None
        items = list(self.source.scan())
        stats.threads_seen = len(items)
        if selector is not None:
            items = [item for item in items if selector.matches(item)]
            if not items:
                stats.notes.append(f"no archive matches {sorted(selector.values)}")
        for item in items:
            try:
                self._update_thread(item, rebuild=rebuild, stats=stats)
            except Exception as exc:  # one broken archive must not stop the others
                log.exception("indexing %s failed", item.thread.key)
                stats.notes.append(f"{item.thread.key} ({item.thread.name}): {type(exc).__name__}: {exc}")
        if selector is None:
            self._remove_vanished({item.thread.key for item in items}, stats)
        self._sync_meta()
        stats.seconds = round(time.monotonic() - started, 3)
        return stats

    def _update_thread(self, item: SourceThread, *, rebuild: bool, stats: IndexStats) -> None:
        key = item.thread.key
        state = self.store.thread_state(key)
        same_source = state is not None and state.source == self.source.name
        if not rebuild and same_source and state is not None and state.fingerprint == item.fingerprint:
            return
        cursor = state.cursor if (same_source and not rebuild and state is not None) else None
        batch = self.source.read(item, cursor)
        versions = self.store.doc_versions(key)
        doc_texts = {
            doc.token: self.source.load_doc(item, doc)
            for doc in batch.docs
            if versions.get(doc.token) != doc.version
        }
        result = self.store.apply(
            batch,
            source=self.source.name,
            fingerprint=item.fingerprint if batch.complete else "",
            doc_texts=doc_texts,
            expected_cursor=state.cursor if state is not None else None,
        )
        if not result.applied:
            stats.notes.append(f"{key}: changed by another indexer meanwhile; will retry next run")
            return
        stats.threads_changed += 1
        stats.threads_rebuilt += int(batch.reset and state is not None)
        stats.messages_added += result.added
        stats.messages_updated += result.updated
        stats.messages_removed += result.removed
        stats.docs_changed += result.docs_changed
        stats.docs_removed += result.docs_removed
        stats.notes.extend(f"{key} ({batch.thread.name}): {note}" for note in batch.notes)

    def _remove_vanished(self, present: set[ThreadKey], stats: IndexStats) -> None:
        stored = self.store.thread_keys()
        vanished = stored - present
        if not vanished:
            return
        if not present:
            stats.notes.append(
                f"the archive looks empty but {len(stored)} thread(s) are indexed; nothing removed "
                "(check that the cache directory is mounted)"
            )
            return
        for key in sorted(vanished, key=str):
            self.store.remove_thread(key)
            stats.threads_removed += 1

    def _sync_meta(self) -> None:
        if self.meta is None:
            return
        meta = self.meta.thread_meta()
        for thread in self.store.list_threads(ThreadScope.everything()):
            entry = meta.get(thread.key)
            names = tuple(sorted({n for n in (entry.names if entry else ()) if n and n != thread.name}))
            status = entry.status if entry else STATUS_NORMAL
            if names != tuple(sorted(thread.alt_names)) or status != thread.status:
                self.store.set_thread_meta(thread.key, alt_names=names, status=status)
