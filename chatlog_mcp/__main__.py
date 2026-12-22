"""``python -m chatlog_mcp stdio|http``: run the MCP server."""

from __future__ import annotations

import argparse
import logging
import sys

from chatlog_core.runtime import Core
from chatlog_core.service import ChatlogService
from chatlog_core.settings import Settings, SettingsError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m chatlog_mcp", description="chatlog 只读 MCP 服务")
    sub = parser.add_subparsers(dest="transport", required=True)
    sub.add_parser("stdio", help="标准输入输出（本机客户端启动本进程）")
    http = sub.add_parser("http", help="Streamable HTTP，路径 /mcp，需要令牌")
    http.add_argument("--host", help="监听地址（默认 CHATLOG_HOST）")
    http.add_argument("--port", type=int, help="端口（默认 CHATLOG_PORT）")
    parser.add_argument("--no-index", action="store_true", help="不在后台增量索引（由外部定时运行 index）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    overrides = {}
    if args.no_index:
        overrides["index_interval"] = 0.0
    if args.transport == "http":
        if args.host:
            overrides["http_host"] = args.host
        if args.port:
            overrides["http_port"] = args.port
    if overrides:
        from dataclasses import replace

        settings = replace(settings, **overrides)

    if args.transport == "stdio":
        return run_stdio(settings)
    import uvicorn

    from chatlog_mcp.app import create_app

    uvicorn.run(create_app(settings), host=settings.http_host, port=settings.http_port, log_level="info")
    return 0


def run_stdio(settings: Settings) -> int:
    """Serve one local client over stdin/stdout; indexes once at start unless disabled."""
    from chatlog_mcp.auth import local_principal
    from chatlog_mcp.server import build_server

    core = Core.open(settings)
    try:
        if settings.index_interval > 0:
            stats = core.indexer.update()
            logging.getLogger("chatlog_mcp").info(
                "index: %d chats changed, +%d messages in %.2fs", stats.threads_changed, stats.messages_added, stats.seconds
            )
        service = ChatlogService(core.store, core.policy, core.state, settings, project_names=core.projects)
        server = build_server(service, local_principal(settings.local_subject), settings=settings)
        server.run("stdio")
    finally:
        core.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
