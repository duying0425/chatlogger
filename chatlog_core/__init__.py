"""chatlog_core: a read-only, derived message index over chatlogger's archives.

Layers (each depends only on the ones above it):

- ``model``: plain data types shared by every layer (aligned with pm-chat/1).
- ``sources``: ``ChatSource`` adapters that read an archive into ``ChatMessage``.
- ``store``: ``MessageStore`` that keeps the derived index (idempotent, rebuildable).
- ``access``: ``Principal`` and ``AccessPolicy``: who may see which threads.
- ``service``: the use cases (list, search, read, digest, docs) that protocol
  adapters such as ``chatlog_mcp`` call.

This package only uses the standard library, so the indexer runs anywhere a
Python 3.11+ with SQLite FTS5 is available.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
