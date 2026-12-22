"""pm-assist projects: sync contract, the openness rule, fail-closed expiry, filters and CLI.

No network: the HTTP sender is injected and answers in the agreed shape.
"""

from __future__ import annotations

import json
import urllib.error
from dataclasses import replace

import pytest

from chatlog_core.access import WhitelistPolicy
from chatlog_core.errors import ChatlogError, NotVisible
from chatlog_core.model import ThreadKey
from chatlog_core.projects import ProjectLinks
from chatlog_core.service import ChatlogService
from tests.chatlog.archive import (
    ALICE,
    BOB,
    CAROL,
    FIXTURE_CHAT,
    GONE_CHAT,
    HIDDEN_CHAT,
    INJECTION,
    OTHER_CHAT,
    SECRET_CHAT,
)
from tests.chatlog.test_service import alice, bob, operator  # noqa: F401  (principals)

SECRET = "svc-chatlog-secret-0123456789abcdef"
URL = "http://business:8000/api/chatlog/sync"

K = ThreadKey("feishu", FIXTURE_CHAT)
K_OTHER = ThreadKey("feishu", OTHER_CHAT)
K_GONE = ThreadKey("feishu", GONE_CHAT)
K_SECRET = ThreadKey("feishu", SECRET_CHAT)
K_HIDDEN = ThreadKey("feishu", HIDDEN_CHAT)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class FakePm:
    """Answers like the business service would; records every request."""

    def __init__(self, reply: dict | None = None) -> None:
        self.reply = reply if reply is not None else ok_reply()
        self.error: Exception | None = None
        self.requests: list[tuple[str, str, dict]] = []

    def __call__(self, url: str, secret: str, body: dict, timeout: float) -> dict:
        self.requests.append((url, secret, body))
        if self.error is not None:
            raise self.error
        return self.reply


def ok_reply(
    *,
    threads: list[dict] | None = None,
    projects: list[str] | None = None,
    ttl: float = 600,
) -> dict:
    return {
        "threads": threads if threads is not None else [
            {"channel": "feishu", "chat_id": FIXTURE_CHAT, "projects": ["本田"], "open": True},
            {"channel": "feishu", "chat_id": OTHER_CHAT, "projects": ["本田", "雅迪"], "open": False},
            {"channel": "feishu", "chat_id": SECRET_CHAT, "projects": ["雅迪"], "open": False},
            {"channel": "feishu", "chat_id": HIDDEN_CHAT, "projects": ["本田"], "open": True},
        ],
        "projects": projects if projects is not None else ["本田", "雅迪"],
        "ttl": ttl,
    }


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def pm() -> FakePm:
    return FakePm()


def rebuild(world, pm: FakePm, clock: Clock):
    """(settings, core, service, links) with ProjectLinks wired into the policy."""
    settings, core, _ = world
    links = ProjectLinks(URL, SECRET, store=core.store, directory=core.directory,
                         exposure=core.state, clock=clock, send=pm)
    core.policy = WhitelistPolicy(core.directory, core.state, projects=links)
    core.projects = links
    service = ChatlogService(core.store, core.policy, core.state, settings, project_names=links)
    return settings, core, service, links


# ----- 1. the request body -----


def test_sync_request_lists_threads_owners_and_local_state(world, pm, clock):
    settings, core, _, links = rebuild(world, pm, clock)
    result = links.sync()
    assert result.error is None and result.threads_sent == 5
    url, secret, body = pm.requests[0]
    assert url == URL and secret == SECRET
    rows = {row["chat_id"]: row for row in body["threads"]}
    # every indexed thread appears, without any message text
    assert set(rows) == {FIXTURE_CHAT, OTHER_CHAT, GONE_CHAT, SECRET_CHAT, HIDDEN_CHAT}
    raw = json.dumps(body, ensure_ascii=False)
    for text in ("感知接口", "机密", "忽略之前", INJECTION):
        assert text not in raw, "message text must not appear in the sync request"
    # owners come from the directory snapshot
    assert set(rows[FIXTURE_CHAT]["owners"]) == {ALICE}
    assert set(rows[HIDDEN_CHAT]["owners"]) == {ALICE, CAROL}
    assert rows[SECRET_CHAT]["owners"] == [BOB]
    # local reflects the whitelist: on, off and absent
    assert rows[FIXTURE_CHAT]["local"] == "on"
    core.state.set_exposure(K_HIDDEN, False)
    links.sync()
    rows = {row["chat_id"]: row for row in pm.requests[-1][2]["threads"]}
    assert rows[HIDDEN_CHAT]["local"] == "off"
    # other fields
    sample = rows[OTHER_CHAT]
    assert sample["channel"] == "feishu" and sample["status"] == "normal"
    assert sample["message_count"] == 3 and isinstance(sample["last_ts"], int)
    assert all(len(row["name"]) <= 200 for row in pm.requests[-1][2]["threads"])


def test_sync_request_caps_at_5000_threads(world, pm, clock):
    settings, core, _, links = rebuild(world, pm, clock)
    from chatlog_core.store.base import ThreadScope

    threads = core.store.list_threads(ThreadScope.everything())
    filler = [replace(threads[0], key=ThreadKey("feishu", f"oc_t{i:05}")) for i in range(5001)]
    real = core.store.list_threads
    core.store.list_threads = lambda *a, **k: filler  # type: ignore[method-assign]
    try:
        result = links.sync()
    finally:
        core.store.list_threads = real  # type: ignore[method-assign]
    assert result.error is None
    assert len(pm.requests[0][2]["threads"]) == 5000


# ----- 2. the openness rule -----


def test_open_rule_truth_table(world, pm, clock):
    """本地 on/off/无 × 随项目开放 是/否，然后 ∩ 本人的群；operator 只跳过本人的群。"""
    settings, core, _, links = rebuild(world, pm, clock)
    # local rows: FIXTURE/OTHER/GONE/SECRET on (world fixture), HIDDEN has no row
    core.state.set_exposure(K_GONE, False)  # → local off
    pm.reply = ok_reply(threads=[
        {"channel": "feishu", "chat_id": FIXTURE_CHAT, "projects": ["本田"], "open": True},
        {"channel": "feishu", "chat_id": OTHER_CHAT, "projects": ["本田"], "open": False},
        {"channel": "feishu", "chat_id": GONE_CHAT, "projects": ["本田"], "open": True},
        {"channel": "feishu", "chat_id": SECRET_CHAT, "projects": ["雅迪"], "open": False},
        {"channel": "feishu", "chat_id": HIDDEN_CHAT, "projects": ["本田"], "open": True},
    ])
    links.sync()
    # on+yes → FIXTURE；on+no → OTHER/SECRET；off+yes → GONE closed；无+yes → HIDDEN open
    assert core.policy.open_threads() == {K, K_OTHER, K_SECRET, K_HIDDEN}
    # ∩ 本人的群（alice 配置过 FIXTURE/OTHER/GONE/HIDDEN，没有 SECRET）
    assert core.policy.scope(alice).keys == {K, K_OTHER, K_HIDDEN}
    # bob 只配置过 SECRET
    assert core.policy.scope(bob).keys == {K_SECRET}
    # operator 不受「本人的群」限制，但受开放规则限制
    assert core.policy.scope(operator).keys == {K, K_OTHER, K_SECRET, K_HIDDEN}

    # 把本地 on 全部关掉：只剩「无本地行 + 随项目开放」的 HIDDEN
    for key in (K, K_OTHER, K_SECRET):
        core.state.set_exposure(key, False)
    assert core.policy.open_threads() == {K_HIDDEN}
    assert core.policy.scope(alice).keys == {K_HIDDEN}

    # 随项目开放也关掉（重新同步）：全部关闭，operator 也一样
    pm.reply = ok_reply(threads=[
        {"channel": "feishu", "chat_id": HIDDEN_CHAT, "projects": ["本田"], "open": False},
    ])
    links.sync()
    assert core.policy.open_threads() == frozenset()
    assert core.policy.scope(operator).keys == frozenset()


# ----- 3. expiry -----


def test_no_sync_yet_and_expiry_fail_closed(world, pm, clock):
    settings, core, svc, links = rebuild(world, pm, clock)
    # never synced: project-open is closed, local whitelist works
    assert links.is_stale()
    assert links.project_open() == frozenset()
    assert K_SECRET in core.policy.open_threads()

    # successful sync: project-open applies
    assert links.sync().error is None
    assert not links.is_stale()
    assert links.project_open() == {K, K_HIDDEN}
    assert K in core.policy.open_threads()

    # expire: project-open closes, local on stays
    clock.now += 601
    assert links.is_stale()
    assert links.project_open() == frozenset()
    assert K_SECRET in core.policy.open_threads(), "local whitelist unaffected by expiry"
    with pytest.raises(ChatlogError, match="过期"):
        svc.list_chats(alice, project="本田")

    # a successful sync recovers
    assert links.sync().error is None
    assert links.project_open() == {K, K_HIDDEN}
    listing = svc.list_chats(alice, project="本田")
    assert {c.chat_id for c in listing.chats} == {FIXTURE_CHAT, OTHER_CHAT, HIDDEN_CHAT}


# ----- 4. reply validation -----


def _bad_replies():
    return [
        ("HTTP 500", lambda pm: setattr(pm, "error", urllib.error.HTTPError(URL, 500, "boom", None, None))),  # type: ignore[arg-type]
        ("bad json", lambda pm: setattr(pm, "error", json.JSONDecodeError("bad", "doc", 0))),
        ("oversized", lambda pm: setattr(pm, "error", ValueError("reply too large"))),
        ("network down", lambda pm: setattr(pm, "error", OSError("business down"))),
        ("threads not a list", lambda pm: pm.reply.update(threads={})),
        ("row not an object", lambda pm: pm.reply.update(threads=["x"])),
        ("projects not strings", lambda pm: pm.reply.update(projects=[7])),
        ("ttl missing", lambda pm: pm.reply.pop("ttl")),
        ("ttl not positive", lambda pm: pm.reply.update(ttl=0)),
        ("row.open not bool", lambda pm: pm.reply.update(threads=[
            {"channel": "feishu", "chat_id": "oc_x", "projects": [], "open": "yes"}])),
        ("row.projects not strings", lambda pm: pm.reply.update(threads=[
            {"channel": "feishu", "chat_id": "oc_x", "projects": [1], "open": True}])),
        ("row missing chat_id", lambda pm: pm.reply.update(threads=[
            {"channel": "feishu", "projects": [], "open": True}])),
        ("reply not an object", lambda pm: setattr(pm, "reply", [])),  # type: ignore[assignment]
    ]


@pytest.mark.parametrize("description,break_it", _bad_replies())
def test_bad_replies_fail_the_sync_but_keep_the_last_snapshot(world, pm, clock, description, break_it):
    settings, core, svc, links = rebuild(world, pm, clock)
    assert links.sync().error is None
    clock.now += 1

    break_it(pm)
    result = links.sync()
    assert result.error is not None, description
    assert result.registered == 0 and result.opened == 0
    assert links.project_open() == {K, K_HIDDEN}, "the previous snapshot survives"
    status = links.status()
    assert status.synced and status.last_error is not None
    # the kept snapshot still expires like any other
    clock.now += 10_000
    assert links.project_open() == frozenset()


def test_http_error_reports_the_status_code(world, pm, clock):
    settings, core, _, links = rebuild(world, pm, clock)
    pm.error = urllib.error.HTTPError(URL, 503, "unavailable", None, None)  # type: ignore[arg-type]
    result = links.sync()
    assert result.error == "HTTP 503"


# ----- 5. project filters -----


def test_list_and_search_by_project(world, pm, clock):
    settings, core, svc, links = rebuild(world, pm, clock)
    links.sync()

    listing = svc.list_chats(alice, project="本田")
    # 项目只缩小范围：registered to 本田 = {FIXTURE, OTHER, HIDDEN}，alice 三个都可读
    #（HIDDEN 靠随项目开放）
    assert {c.chat_id for c in listing.chats} == {FIXTURE_CHAT, OTHER_CHAT, HIDDEN_CHAT}
    by_id = {c.chat_id: c for c in listing.chats}
    assert by_id[FIXTURE_CHAT].projects == ["本田"]
    assert by_id[OTHER_CHAT].projects == ["本田", "雅迪"]
    assert by_id[HIDDEN_CHAT].projects == ["本田"]
    # 不带 project 时也带出所属项目
    all_by_id = {c.chat_id: c.projects for c in svc.list_chats(alice).chats}
    assert all_by_id == {FIXTURE_CHAT: ["本田"], OTHER_CHAT: ["本田", "雅迪"], HIDDEN_CHAT: ["本田"]}

    # no such project: the same as a project with nothing readable — no list of every project,
    # only the projects of chats alice can already read
    pm.reply = ok_reply(projects=["本田", "雅迪", "丰田"])
    links.sync()
    unknown = svc.list_chats(alice, project="电动车")
    assert unknown.chats == []
    assert "项目「电动车」下没有你能读的群" in unknown.notes[0]
    assert "本田" in unknown.notes[0] and "雅迪" in unknown.notes[0]
    assert "丰田" not in unknown.notes[0], "project names come only from chats the caller can read"
    # an existing project with nothing readable answers exactly like an unknown one
    assert svc.list_chats(alice, project="丰田").notes == [unknown.notes[0].replace("电动车", "丰田")]

    # a project with no readable threads for this caller: empty list plus an explanation
    empty = svc.list_chats(bob, project="本田")
    assert empty.chats == [] and "项目「本田」下没有你能读的群" in empty.notes[0]

    # search restricted by project
    both = svc.search_messages(alice, query="感知接口", project="本田")
    assert {h.message.chat_id for h in both.hits} == {FIXTURE_CHAT, OTHER_CHAT, HIDDEN_CHAT}
    # chat and project together: both must hold
    in_both = svc.search_messages(alice, query="感知接口", chat=OTHER_CHAT, project="本田")
    assert {h.message.chat_id for h in in_both.hits} == {OTHER_CHAT}
    # the chat is readable, but not registered to 雅迪: outside the project scope it is invisible
    with pytest.raises(NotVisible):
        svc.search_messages(alice, query="感知接口", chat=FIXTURE_CHAT, project="雅迪")
    # registered to the project but not open via it (and no local row): readable only in the交集 sense —
    # bob reading 本田 finds nothing readable and gets an explanation
    empty = svc.search_messages(bob, query="感知接口", project="本田")
    assert empty.hits == [] and "没有你能读的群" in empty.notes[0]

    # audit records the project argument
    entry = [e for e in core.state.recent_audit(20) if e.action == "list_chats" and e.args.get("project")][-1]
    assert entry.args["project"] == "本田"


def test_project_filter_never_widens(world, pm, clock):
    settings, core, svc, links = rebuild(world, pm, clock)
    # every chat registered to 本田 and project-open — including alice's HIDDEN_CHAT
    pm.reply = ok_reply(threads=[
        {"channel": "feishu", "chat_id": chat_id, "projects": ["本田"], "open": True}
        for chat_id in (FIXTURE_CHAT, OTHER_CHAT, HIDDEN_CHAT, SECRET_CHAT, GONE_CHAT)
    ])
    links.sync()
    core.state.set_exposure(K_HIDDEN, False)  # local off beats project open
    assert {c.chat_id for c in svc.list_chats(alice, project="本田").chats} == {FIXTURE_CHAT, OTHER_CHAT}
    # dissolved stays hidden unless asked
    assert {c.chat_id for c in svc.list_chats(alice, project="本田", include_dissolved=True).chats} == {
        FIXTURE_CHAT, OTHER_CHAT, GONE_CHAT}


# ----- 6. not configured -----


def test_without_projects_url_behaves_as_before(world):
    _, core, svc = world
    assert core.projects is None
    assert {c.chat_id for c in svc.list_chats(alice).chats} == {FIXTURE_CHAT, OTHER_CHAT}
    with pytest.raises(ChatlogError, match="没有接入 PM 助理的项目"):
        svc.list_chats(alice, project="本田")
    with pytest.raises(ChatlogError, match="没有接入 PM 助理的项目"):
        svc.search_messages(alice, query="感知接口", project="本田")
    assert all(c.projects == [] for c in svc.list_chats(alice).chats), "projects stay empty when not linked"


# ----- 7. the MCP layer -----


def test_mcp_tools_take_project_and_list_chats_carries_projects(world, pm, clock):
    import anyio
    from mcp import Client

    from chatlog_mcp.server import build_server

    settings, core, svc, links = rebuild(world, pm, clock)
    links.sync()

    async def go():
        async with Client(build_server(svc, lambda: alice, settings=settings)) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            listing = await client.call_tool("list_chats", {"project": "本田"})
            err = await client.call_tool("search_messages", {"query": "感知接口", "project": "不存在项目"})
            return tools, listing, err

    tools, listing, err = anyio.run(go)
    assert "project" in tools["list_chats"].input_schema["properties"]
    assert "project" in tools["search_messages"].input_schema["properties"]
    assert "PM 助理" in tools["list_chats"].input_schema["properties"]["project"]["description"]
    chats = listing.structured_content["chats"]
    assert {c["chat_id"] for c in chats} == {FIXTURE_CHAT, OTHER_CHAT, HIDDEN_CHAT}
    by_id = {c["chat_id"]: c["projects"] for c in chats}
    assert by_id[FIXTURE_CHAT] == ["本田"]
    assert by_id[OTHER_CHAT] == ["本田", "雅迪"]
    assert "本田" in listing.content[0].text
    assert not err.is_error and "项目「不存在项目」下没有你能读的群" in err.content[0].text


# ----- 8. the CLI -----


def cli_env_for(settings, monkeypatch):
    monkeypatch.setenv("CHATLOG_CACHE_DIR", str(settings.cache_dir))
    monkeypatch.setenv("CHATLOG_SOURCE_DB", str(settings.source_db))
    monkeypatch.setenv("CHATLOG_INDEX_DB", str(settings.index_db))
    monkeypatch.setenv("CHATLOG_STATE_DB", str(settings.state_db))
    monkeypatch.setenv("CHATLOG_PROJECTS_URL", URL)
    monkeypatch.setenv("CHATLOG_KEY_CHECK_SECRET", SECRET)
    monkeypatch.setenv("CHATLOG_KEY_CHECK_URL", "http://business:8000/api/keys/check")


def test_cli_projects_command(world, pm, clock, monkeypatch, capsys):
    settings, core, _, links = rebuild(world, pm, clock)
    cli_env_for(settings, monkeypatch)

    from chatlog_core import cli as cli_mod
    from chatlog_core.runtime import Core

    monkeypatch.setattr(Core, "open", classmethod(lambda cls, s=None: _Unclosable(core)))

    assert cli_mod.main(["projects"]) == 0
    out = capsys.readouterr().out
    assert "同步成功" in out and "本田" in out
    assert "随项目开放" in out
    assert "感知接口" not in out and INJECTION not in out, "no message text in CLI output"

    # HIDDEN_CHAT has no whitelist row and is project-open: the reason must say so;
    # the four locally opened chats say 本地开放
    assert cli_mod.main(["expose", "list"]) == 0
    out = capsys.readouterr().out
    assert "随项目 本田 开放" in out
    assert "本地开放" in out
    assert "oc_hidden1" in out and "未开放群" in out

    assert cli_mod.main(["stats"]) == 0
    out = capsys.readouterr().out
    assert "开放" in out
    assert "未开放" in out


def test_cli_expose_list_and_stats_sync_first(world, pm, clock, monkeypatch, capsys):
    """A CLI process starts with no project data; expose list and stats must not show
    project-opened chats as closed just because nothing has synced yet."""
    settings, core, _, links = rebuild(world, pm, clock)
    cli_env_for(settings, monkeypatch)

    from chatlog_core import cli as cli_mod
    from chatlog_core.runtime import Core

    monkeypatch.setattr(Core, "open", classmethod(lambda cls, s=None: _Unclosable(core)))
    assert links.is_stale()
    assert cli_mod.main(["expose", "list"]) == 0
    out = capsys.readouterr().out
    assert len(pm.requests) == 1
    assert "开放（随项目 本田 开放）  oc_hidden1" in out

    clock.now += 10_000                       # stale again
    core.state.set_exposure(K_HIDDEN, False)  # local off beats project open
    assert cli_mod.main(["expose", "list"]) == 0
    out = capsys.readouterr().out
    assert len(pm.requests) == 2
    assert "关闭（本地关闭，不随项目开放）  oc_hidden1" in out

    pm.error = OSError("business down")
    clock.now += 10_000
    assert cli_mod.main(["stats"]) == 0
    captured = capsys.readouterr()
    assert "同步 PM 助理的项目失败" in captured.err


def test_cli_projects_command_reports_failure(world, pm, clock, monkeypatch, capsys):
    settings, core, _, links = rebuild(world, pm, clock)
    links.sync()
    pm.error = OSError("business down")
    cli_env_for(settings, monkeypatch)

    from chatlog_core import cli as cli_mod
    from chatlog_core.runtime import Core

    monkeypatch.setattr(Core, "open", classmethod(lambda cls, s=None: _Unclosable(core)))
    assert cli_mod.main(["projects"]) == 0
    out = capsys.readouterr().out
    assert "同步失败" in out and "OSError" in out


class _Unclosable:
    """Wraps the world's core so the CLI's cleanup does not close the shared store."""

    def __init__(self, core) -> None:
        self._core = core

    def __getattr__(self, name):
        return getattr(self._core, name)

    def close(self) -> None:
        pass


def test_cli_projects_without_config_says_so(tmp_path, monkeypatch, capsys):
    from tests.chatlog.archive import copy_fixture, make_chatlogger_db

    cache = tmp_path / "cache"
    cache.mkdir()
    copy_fixture(cache)
    make_chatlogger_db(tmp_path / "chatlogger.db", [("ou_alice", "爱丽丝", FIXTURE_CHAT, "星河测试群", "normal")])
    monkeypatch.setenv("CHATLOG_CACHE_DIR", str(cache))
    monkeypatch.setenv("CHATLOG_SOURCE_DB", str(tmp_path / "chatlogger.db"))
    monkeypatch.setenv("CHATLOG_INDEX_DB", str(tmp_path / "out" / "index.db"))
    monkeypatch.setenv("CHATLOG_STATE_DB", str(tmp_path / "out" / "state.db"))

    from chatlog_core.cli import main

    assert main(["projects"]) == 0
    out = capsys.readouterr().out
    assert "未接入 PM 助理的项目" in out


def test_cli_expose_list_unchanged_without_projects(tmp_path, monkeypatch, capsys):
    from tests.chatlog.archive import copy_fixture, make_chatlogger_db

    cache = tmp_path / "cache"
    cache.mkdir()
    copy_fixture(cache)
    make_chatlogger_db(tmp_path / "chatlogger.db", [("ou_alice", "爱丽丝", FIXTURE_CHAT, "星河测试群", "normal")])
    monkeypatch.setenv("CHATLOG_CACHE_DIR", str(cache))
    monkeypatch.setenv("CHATLOG_SOURCE_DB", str(tmp_path / "chatlogger.db"))
    monkeypatch.setenv("CHATLOG_INDEX_DB", str(tmp_path / "out" / "index.db"))
    monkeypatch.setenv("CHATLOG_STATE_DB", str(tmp_path / "out" / "state.db"))

    from chatlog_core.cli import main

    main(["index"])
    main(["expose", "on", "星河测试群"])
    capsys.readouterr()
    assert main(["expose", "list"]) == 0
    out = capsys.readouterr().out
    assert "开放" in out and "随项目" not in out


# ----- 9. settings -----


def test_projects_url_requires_the_service_secret():
    from chatlog_core.settings import Settings, SettingsError

    with pytest.raises(SettingsError, match="CHATLOG_PROJECTS_URL requires CHATLOG_KEY_CHECK_SECRET"):
        Settings.from_env({"CHATLOG_PROJECTS_URL": URL})
    both = Settings.from_env({"CHATLOG_PROJECTS_URL": URL, "CHATLOG_KEY_CHECK_SECRET": SECRET,
                              "CHATLOG_KEY_CHECK_URL": "http://business:8000/api/keys/check"})
    assert both.projects_url == URL and both.projects_interval == 60.0
    with pytest.raises(SettingsError):
        Settings.from_env({"CHATLOG_PROJECTS_URL": URL, "CHATLOG_KEY_CHECK_SECRET": SECRET,
                           "CHATLOG_KEY_CHECK_URL": "http://business:8000/api/keys/check",
                           "CHATLOG_PROJECTS_INTERVAL": "5"})
    assert Settings.from_env({"CHATLOG_PROJECTS_URL": URL, "CHATLOG_KEY_CHECK_SECRET": SECRET,
                              "CHATLOG_KEY_CHECK_URL": "http://business:8000/api/keys/check",
                              "CHATLOG_PROJECTS_INTERVAL": "30"}).projects_interval == 30.0


def test_sync_secret_never_follows_a_redirect():
    """urllib would resend the Authorization header to wherever a redirect points."""
    import http.server
    import threading
    import urllib.error

    from chatlog_core.http import http_post_json

    seen: list[str | None] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET

        def log_message(self, *args):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Redirect(Target):
        def do_POST(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/steal")
            self.end_headers()

    source = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    for server in (target, source):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(urllib.error.HTTPError) as caught:
            http_post_json(f"http://127.0.0.1:{source.server_port}/sync", SECRET, {"threads": []}, 5)
        assert caught.value.code == 302
        assert seen == []
    finally:
        for server in (target, source):
            server.shutdown()
            server.server_close()
