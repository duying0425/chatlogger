"""Operator command line for the index and the whitelist.

The CLI runs with the operator's rights: ``search`` and ``check`` read every
indexed thread regardless of the whitelist, because whoever can run it can
read the archive files anyway. ``search --as OPEN_ID`` applies the same
policy a personal key for that person would get. Personal tokens are gone —
``token …`` says where to get a key instead.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import sys
from collections.abc import Sequence
from dataclasses import asdict

from chatlog_core.model import CHANNEL_FEISHU, ThreadKey
from chatlog_core.runtime import Core
from chatlog_core.settings import ENV, SettingsError
from chatlog_core.store.base import MessageFilter, ThreadScope
from chatlog_core.text import TimeParseError, format_ms, parse_moment, search_terms, snippet

_RAW_HEADER = re.compile(
    r"^(?:<!-- msg_pos:\d+ msg_id:\S+ -->\n)?"
    r"(?:\*\*.+?\*\*\s*&nbsp;\s*`\d{4}-\d{2}-\d{2} [\d:]+`|\*系统消息 · \d{4}-\d{2}-\d{2} [\d:]+\*)\s*(?:\n|$)"
)
_SEPARATOR = "\n\n---\n\n"


def count_archive_blocks(text: str) -> int:
    """Messages in a raw archive, counted by the writer's own separator, independently of the parser."""
    chunks = text.replace("\r\n", "\n").split(_SEPARATOR)
    return sum(1 for chunk in chunks if _RAW_HEADER.match(chunk.lstrip("\n")))


class CliError(Exception):
    """A user-facing error: printed without a traceback."""


def resolve_chat(core: Core, value: str) -> ThreadKey:
    """A thread key from ``oc_xxx``, ``channel:id`` or a (unique) chat name."""
    value = value.strip()
    if value.startswith("oc_"):
        return ThreadKey(CHANNEL_FEISHU, value)
    if ":" in value:
        try:
            return ThreadKey.parse(value)
        except ValueError:
            pass
    threads = core.store.list_threads(ThreadScope.everything(), name_query=value)
    exact = [t for t in threads if value == t.name or value in t.alt_names]
    if len(exact) == 1:
        return exact[0].key
    if len(threads) == 1:
        return threads[0].key
    if not threads:
        raise CliError(f"找不到会话 {value!r}；用 stats 查看已索引的会话，或直接写 oc_ 开头的群 ID")
    names = "、".join(f"{t.name}（{t.key.external_id}）" for t in threads[:10])
    raise CliError(f"{value!r} 对应多个会话：{names}；请写群 ID")


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


# ----- commands -----


def cmd_index(core: Core, args: argparse.Namespace) -> int:
    stats = core.indexer.update(only=args.chat or None, rebuild=args.rebuild)
    if args.json:
        _print_json(asdict(stats))
        return 0
    print(
        f"用时 {stats.seconds:.2f} 秒；会话 {stats.threads_seen} 个，更新 {stats.threads_changed} 个"
        f"（整群重读 {stats.threads_rebuilt}，移除 {stats.threads_removed}）；"
        f"消息新增 {stats.messages_added}、更新 {stats.messages_updated}、移除 {stats.messages_removed}；"
        f"文档快照更新 {stats.docs_changed}、移除 {stats.docs_removed}"
    )
    for note in stats.notes:
        print(f"  - {note}")
    return 0


def cmd_stats(core: Core, args: argparse.Namespace) -> int:
    stats = core.store.stats()
    _sync_projects(core)
    exposed = core.policy.open_threads()
    tz = core.settings.archive_tz
    if args.json:
        _print_json(
            {
                "threads": stats.threads,
                "messages": stats.messages,
                "docs": stats.docs,
                "index_db": str(core.settings.index_db),
                "by_thread": [
                    {**asdict(t), "key": str(t.key), "exposed": t.key in exposed} for t, _ in stats.by_thread
                ],
            }
        )
        return 0
    print(f"索引 {core.settings.index_db}：会话 {stats.threads} 个，消息 {stats.messages} 条，文档快照 {stats.docs} 份")
    for thread, count in stats.by_thread:
        flag = "开放" if thread.key in exposed else "未开放"
        status = "" if thread.status == "normal" else f" [{thread.status}]"
        print(
            f"  {thread.key.external_id}  {thread.name}{status}  {count} 条  "
            f"{format_ms(thread.first_ts, tz, seconds=False) or '-'} ~ {format_ms(thread.last_ts, tz, seconds=False) or '-'}"
            f"  文档 {thread.doc_count}  {flag}"
        )
    return 0


def cmd_search(core: Core, args: argparse.Namespace) -> int:
    tz = core.settings.archive_tz
    terms = search_terms(" ".join(args.query))
    if not terms:
        raise CliError("请给出检索词")
    try:
        since = parse_moment(args.since, tz) if args.since else None
        until = parse_moment(args.until, tz, end_of_day=True) if args.until else None
    except TimeParseError as exc:
        raise CliError(str(exc)) from exc
    thread = resolve_chat(core, args.chat) if args.chat else None
    if args.as_subject:
        from chatlog_core.access import Principal

        scope = core.policy.scope(Principal(args.as_subject, "cli"), include_dissolved=args.include_dissolved)
        print(f"按 {args.as_subject} 的权限检索：可见会话 {len(scope.keys or ())} 个")
    else:
        scope = ThreadScope.everything(include_dissolved=True)
        print("以管理员身份检索全部已索引会话（不受白名单限制）")
    hits = core.store.search(
        scope, terms, MessageFilter(since=since, until=until, sender=args.sender, thread=thread), limit=args.limit
    )
    names = {t.key: t.name for t in core.store.list_threads(ThreadScope.everything())}
    for hit in hits:
        text, _ = snippet(hit.text, terms, 160)
        print(f"{format_ms(hit.ts, tz)}  {names.get(hit.thread, hit.thread.external_id)}  {hit.sender_name}  [{hit.msg_id}]")
        print(f"    {text}")
    print(f"共 {len(hits)} 条（上限 {args.limit}）")
    return 0


def cmd_expose(core: Core, args: argparse.Namespace) -> int:
    if args.action == "list":
        entries = core.state.exposure()
        names = {t.key: t.name for t in core.store.list_threads(ThreadScope.everything())}
        if core.projects is None:
            if not entries:
                print("白名单为空：所有会话都未开放")
            for entry in entries:
                state = "开放" if entry.exposed else "关闭"
                note = f"  备注：{entry.note}" if entry.note else ""
                print(f"  {state}  {entry.key.external_id}  {names.get(entry.key, '（未索引）')}  {entry.updated_at}{note}")
            return 0
        return _expose_list_with_projects(core, entries, names)
    if not args.chats:
        raise CliError("请写要开关的会话（群 ID 或群名）")
    indexed = core.store.thread_keys()
    for value in args.chats:
        key = resolve_chat(core, value)
        core.state.set_exposure(key, args.action == "on", note=args.note, actor="cli")
        warn = "" if key in indexed else "（尚未索引）"
        print(f"{'已开放' if args.action == 'on' else '已关闭'} {key.external_id}{warn}")
    return 0


def _expose_list_with_projects(core: Core, entries: list, names: dict) -> int:
    """``expose list`` with projects linked: local whitelist rows plus project-opened threads."""
    _sync_projects(core)
    by_key = {entry.key: entry for entry in entries}
    open_keys = core.policy.open_threads()
    project_open = core.projects.project_open()
    if not by_key and not project_open:
        print("白名单为空，也没有随项目开放的群：所有会话都未开放")
        return 0
    for key in sorted({*by_key, *project_open}, key=str):
        entry = by_key.get(key)
        projects = core.projects.projects_of(key)
        if entry is not None and entry.exposed:
            reason = "本地开放"
        elif entry is not None:
            reason = "本地关闭" + ("，不随项目开放" if key in project_open else "")
        else:
            reason = f"随项目 {'、'.join(projects)} 开放" if projects else "随项目开放"
        state = "开放" if key in open_keys else "关闭"
        projects_note = f"  项目：{'、'.join(projects)}" if projects else ""
        updated = f"  {entry.updated_at}" if entry is not None else ""
        note = f"  备注：{entry.note}" if entry is not None and entry.note else ""
        print(f"  {state}（{reason}）  {key.external_id}  {names.get(key, '（未索引）')}{updated}{projects_note}{note}")
    return 0


def _sync_projects(core: Core) -> None:
    """A CLI process starts with no project data: sync once so 随项目开放 shows as it is now."""
    if core.projects is not None and core.projects.is_stale():
        result = core.projects.sync()
        if result.error:
            print(f"注意：同步 PM 助理的项目失败（{result.error}），下面只按本地白名单算开放", file=sys.stderr)


def cmd_projects(core: Core, args: argparse.Namespace) -> int:
    """Sync once and print the state of the project mirror (no message text)."""
    if core.projects is None:
        print("未接入 PM 助理的项目（CHATLOG_PROJECTS_URL 没有配置）；开放规则只看本地白名单")
        return 0
    result = core.projects.sync()
    if args.json:
        status = core.projects.status()
        _print_json({
            "result": asdict(result),
            "status": {**asdict(status), "last_success": status.last_success},
            "projects": [
                {"name": name, "threads": sorted(str(k) for k in core.projects.threads_in(name))}
                for name in core.projects.known_projects()
            ],
        })
        return 0
    if result.error:
        print(f"同步失败：{result.error}")
        print("保留上一次的数据；恢复前「随项目开放」按过期规则处理")
    else:
        print(f"同步成功：发送 {result.threads_sent} 个群，登记 {result.registered} 个，随项目开放 {result.opened} 个"
              f"（用时 {result.seconds:.2f} 秒）")
    status = core.projects.status()
    if status.last_error:
        print(f"最近一次失败：{status.last_error}")
    print(f"状态：{'过期' if status.stale else '有效'}；项目：{'、'.join(status.projects) or '（暂无）'}")
    names = {t.key: t.name for t in core.store.list_threads(ThreadScope.everything())}
    for name in core.projects.known_projects():
        for key in sorted(core.projects.threads_in(name), key=str):
            open_via = "随项目开放" if key in core.projects.project_open() else "未随项目开放"
            print(f"  {name}  {key.external_id}  {names.get(key, '（未索引）')}  {open_via}")
    return 0


def cmd_check(core: Core, args: argparse.Namespace) -> int:
    """Compare the index with the raw archive and probe search with sampled messages.

    Prints counts only, never message text, so the output can be shared.
    """
    problems = 0
    indexed = {t.key: t for t in core.store.list_threads(ThreadScope.everything())}
    for item in core.source.scan():
        md = core.settings.cache_dir / item.thread.source_ref
        raw = count_archive_blocks(md.read_text(encoding="utf-8", errors="replace"))
        thread = indexed.get(item.thread.key)
        count = thread.message_count if thread else 0
        if raw != count:
            problems += 1
            print(f"  数量不符 {item.thread.key.external_id}：归档中 {raw} 条，索引 {count} 条")
    print(f"会话对账：{len(indexed)} 个会话，{problems} 个数量不符")

    everything = ThreadScope.everything()
    rng = random.Random(args.seed)
    candidates = [
        (message, words)
        for message in core.store.messages(everything, MessageFilter(), limit=10**9)
        if (words := [w for w in message.text.split() if len(w) >= 5])
    ]
    sample = rng.sample(candidates, min(args.sample, len(candidates)))
    found = {"fts": 0, "like": 0}
    for message, words in sample:
        word = rng.choice(words)
        for kind, width in (("fts", 5), ("like", 2)):
            start = rng.randrange(0, len(word) - width + 1)
            flt = MessageFilter(thread=message.thread, since=message.ts, until=message.ts + 1)
            hits = core.store.search(everything, (word[start : start + width],), flt, limit=500)
            found[kind] += any(h.row_id == message.row_id for h in hits)
    print(
        f"检索抽查：{len(sample)} 条消息，全文检索命中 {found['fts']}/{len(sample)}，"
        f"短词检索命中 {found['like']}/{len(sample)}"
    )
    ok = problems == 0 and found["fts"] == len(sample) and found["like"] == len(sample)
    return 0 if ok else 1


# ----- parser -----


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m chatlog_core",
        description="chatlog 索引、白名单与检索的管理命令",
        epilog="环境变量：" + "，".join(ENV),
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("index", help="增量索引（--rebuild 全量重读）")
    p.add_argument("--chat", action="append", help="只处理这个群（群 ID 或群名），可重复")
    p.add_argument("--rebuild", action="store_true", help="不看变更标记，整群重读")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("stats", help="索引概况")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("search", help="检索消息")
    p.add_argument("query", nargs="+")
    p.add_argument("--chat")
    p.add_argument("--sender")
    p.add_argument("--since", help="YYYY-MM-DD[ HH:MM]、today、7d")
    p.add_argument("--until", help="同上；只写日期时包含当天")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--as", dest="as_subject", metavar="OPEN_ID", help="按这个人的权限检索（白名单 ∩ 本人配置的群）")
    p.add_argument("--include-dissolved", action="store_true")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("expose", help="对 AI 开放或关闭会话（默认全部关闭）")
    p.add_argument("action", choices=["list", "on", "off"])
    p.add_argument("chats", nargs="*", help="群 ID 或群名")
    p.add_argument("--note", help="备注，例如开放原因")
    p.set_defaults(func=cmd_expose)

    p = sub.add_parser("projects", help="同步 PM 助理的项目登记并查看（需要 CHATLOG_PROJECTS_URL）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_projects)

    p = sub.add_parser("check", help="对账：索引条数与归档一致，抽样检索能命中（只输出数字）")
    p.add_argument("--sample", type=int, default=50)
    p.add_argument("--seed", type=int, default=None)
    p.set_defaults(func=cmd_check)
    return parser


TOKEN_HINT = "个人令牌已取消：请在 PM 助理网页「个人密钥」生成密钥，用途选「聊天记录只读」。"
"""``token`` 子命令没了，argparse 认不出来时给这句提示。"""


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "token":
        print(TOKEN_HINT)
        return 2
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        core = Core.open()
    except SettingsError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    try:
        return int(args.func(core, args))
    except CliError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        core.close()
