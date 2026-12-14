"""Who is calling and which threads they may read.

A thread is readable only when all of these hold:

1. it is in the caller's own chatlogger configuration (``ChatDirectory``),
   unless the caller is the local operator (stdio on the server, the CLI);
2. it has been opened on the exposure whitelist (closed by default);
3. it is inside the token's own chat restriction, if the token has one;
4. it is not dissolved, unless dissolved threads are explicitly requested.

The resulting ``ThreadScope`` is what the store applies inside every query.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from chatlog_core.model import ThreadKey
from chatlog_core.store.base import ThreadScope

SCOPE_READ = "chatlog:read"
"""OAuth scope (and personal-token scope) that grants the read-only tools."""


@dataclass(frozen=True, slots=True)
class Principal:
    """An authenticated caller.

    ``subject`` is the Feishu open_id for people (or ``local:<name>`` for the
    operator). ``chats`` narrows a token to specific threads; ``None`` means
    no extra restriction. ``operator`` skips rule 1 (own configuration) but
    never the whitelist.
    """

    subject: str
    client: str
    scopes: frozenset[str] = frozenset({SCOPE_READ})
    chats: frozenset[ThreadKey] | None = None
    operator: bool = False

    def can(self, scope: str) -> bool:
        return scope in self.scopes


@runtime_checkable
class ChatDirectory(Protocol):
    """Read-only view of which threads each person has configured in chatlogger."""

    def threads_of(self, subject: str) -> frozenset[ThreadKey]:
        """Threads the person (open_id) has configured; empty if unknown."""
        ...


@runtime_checkable
class ExposureRegistry(Protocol):
    """The whitelist of threads opened to AI clients."""

    def exposed(self) -> frozenset[ThreadKey]:
        ...


@runtime_checkable
class AccessPolicy(Protocol):
    """Turns a principal into the scope every query is restricted to."""

    def scope(self, principal: Principal, *, include_dissolved: bool = False) -> ThreadScope:
        ...


class WhitelistPolicy:
    """The policy described in the module docstring."""

    def __init__(self, directory: ChatDirectory, exposure: ExposureRegistry) -> None:
        self._directory = directory
        self._exposure = exposure

    def scope(self, principal: Principal, *, include_dissolved: bool = False) -> ThreadScope:
        """Threads that pass every rule; an empty scope when nothing does."""
        if not principal.can(SCOPE_READ):
            return ThreadScope.only((), include_dissolved=include_dissolved)
        keys: frozenset[ThreadKey] = self._exposure.exposed()
        if not principal.operator:
            keys &= self._directory.threads_of(principal.subject)
        if principal.chats is not None:
            keys &= principal.chats
        return ThreadScope.only(keys, include_dissolved=include_dissolved)


def thread_keys(values: Iterable[str], *, default_channel: str) -> frozenset[ThreadKey]:
    """Parse ``oc_xxx`` or ``channel:id`` strings into keys."""
    keys = set()
    for value in values:
        value = value.strip()
        if not value:
            continue
        keys.add(ThreadKey.parse(value) if ":" in value else ThreadKey(default_channel, value))
    return frozenset(keys)
