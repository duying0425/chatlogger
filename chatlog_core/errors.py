"""Errors every layer can raise; ``chatlog_core.service`` re-exports them.

The message of a ``ChatlogError`` is shown to the model as is, so it says what
the caller can do about the problem. Transport layers (MCP, CLI) turn these
into their own error replies without adding anything.
"""

from __future__ import annotations


class ChatlogError(Exception):
    """A problem the caller can fix; the message is shown to the model as is."""

    code = "invalid"


class InvalidRequest(ChatlogError):
    code = "invalid"


class NotVisible(ChatlogError):
    """Unknown, or not open to this caller: the two are deliberately indistinguishable."""

    code = "not_visible"


class RateLimited(ChatlogError):
    code = "rate_limited"


class ProjectFilterError(ChatlogError):
    """A ``project`` filter that cannot be applied: pm-assist not linked, or its data
    is stale. An unknown project is not an error (it narrows to nothing)."""

    code = "invalid"
