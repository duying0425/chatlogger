"""Who is calling and which threads they may read.

A thread is readable only when all of these hold:

1. it is open on the exposure whitelist — with pm-assist projects linked
   (``CHATLOG_PROJECTS_URL``) the rule is
   开放 = 本地 on ∪（随项目开放 − 本地 off）: a local ``expose off`` always
   wins, a local ``expose on`` is always open, and pm-assist may open a thread
   with its project («对 AI 开放聊天记录» on and the thread not separately
   closed there). Project-opened threads expire with the synced data
   (fail closed);
2. it is in the caller's own chatlogger configuration (``ChatDirectory``),
   unless the caller is the local operator (stdio on the server, the CLI);
3. it is not dissolved, unless dissolved threads are explicitly requested.

``project=…`` narrows the scope to the threads pm-assist registered under that
project; it never widens anything. The resulting ``ThreadScope`` is what the
store applies inside every query.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from chatlog_core.errors import ProjectFilterError
from chatlog_core.model import ThreadKey
from chatlog_core.projects import ProjectLinks
from chatlog_core.store.base import ThreadScope

SCOPE_READ = "chatlog:read"
"""OAuth and pm-assist-key scope that grants the read-only tools."""


@dataclass(frozen=True, slots=True)
class Principal:
    """An authenticated caller.

    ``subject`` is the Feishu open_id for people (or ``local:<name>`` for the
    operator). ``operator`` skips rule 2 (own configuration) but never the
    whitelist.
    """

    subject: str
    client: str
    scopes: frozenset[str] = frozenset({SCOPE_READ})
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

    def closed(self) -> frozenset[ThreadKey]:
        ...


@runtime_checkable
class AccessPolicy(Protocol):
    """Turns a principal into the scope every query is restricted to."""

    def scope(
        self, principal: Principal, *, include_dissolved: bool = False, project: str | None = None
    ) -> ThreadScope:
        ...


class WhitelistPolicy:
    """The policy described in the module docstring."""

    def __init__(self, directory: ChatDirectory, exposure: ExposureRegistry,
                 projects: ProjectLinks | None = None) -> None:
        self._directory = directory
        self._exposure = exposure
        self._projects = projects

    def open_threads(self) -> frozenset[ThreadKey]:
        """Threads open to AI clients: 本地 on ∪（随项目开放 − 本地 off）."""
        keys = self._exposure.exposed()
        if self._projects is not None:
            keys = keys | (self._projects.project_open() - self._exposure.closed())
        return keys

    def scope(self, principal: Principal, *, include_dissolved: bool = False,
              project: str | None = None) -> ThreadScope:
        """Threads that pass every rule; an empty scope when nothing does."""
        if not principal.can(SCOPE_READ):
            return ThreadScope.only((), include_dissolved=include_dissolved)
        keys = self.open_threads()
        if not principal.operator:
            keys &= self._directory.threads_of(principal.subject)
        scope = ThreadScope.only(keys, include_dissolved=include_dissolved)
        if project is not None:
            scope = scope.narrowed(self._project_threads(project))
        return scope

    def _project_threads(self, project: str) -> frozenset[ThreadKey]:
        """Threads registered under ``project``; errors only when the filter cannot work at all.

        An unknown project name narrows to nothing, exactly like a project with no
        readable threads: the caller learns no project names beyond those of the
        threads it can already read (``ChatlogService`` hints with those)."""
        if self._projects is None:
            raise ProjectFilterError("本服务没有接入 PM 助理的项目，不能按项目查；去掉 project 查全部。")
        if self._projects.is_stale():
            raise ProjectFilterError("项目信息过期，稍后再试；同步恢复前不能按项目查。")
        return self._projects.threads_in(project)
