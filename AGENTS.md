# chatlogger 编码约定（给编码智能体和开发者）

本仓库有两部分：

- chatlogger 本体（`app.py`、`feishu.py`、`local_cache.py`、`models.py` 等）：Flask 应用，把飞书群消息同步到多维表格和本地 Markdown 缓存。
- chatlog MCP（`chatlog_core/`、`chatlog_mcp/`）：旁路的只读服务，从 Markdown 缓存建派生索引，以 MCP 工具和资源提供检索。方案见 Claude Doc《chatlogger MCP 化方案》。

## chatlog MCP 的硬规则

- 新代码只放在 `chatlog_core/`、`chatlog_mcp/`、`tests/chatlog/`，不改 chatlogger 的同步、认证和缓存写入逻辑。只读 `cache/` 和 `chatlogger.db`（只读打开，且只读 `users` 的 id/open_id/name 和 `chats` 的配置列，绝不读 token 列）。
- 分层，上层只依赖下层的接口：
  - `chatlog_core.sources`：`ChatSource`（读归档为 `ChatMessage`，自己管增量游标）
  - `chatlog_core.store`：`MessageStore`（派生索引，幂等写入，按 `ThreadScope` 查询）
  - `chatlog_core.access`：`Principal`、`AccessPolicy`（谁能看哪些群）
  - `chatlog_core.service`：用例（列会话、检索、读原文、按天汇总、读文档），协议适配层只调用它
  - `chatlog_mcp`：MCP 协议适配，只做参数校验、格式化和引用，不读文件、不写 SQL
- 新的数据来源（微信上传、飞书事件归档、`pm-chat/1`）只加新的 `ChatSource`，不改上层。
- 权限过滤在 SQL 里做（`ThreadScope` 进入查询条件），不要查完再筛。每个工具和资源都先解析调用人、过权限，再查询。
- 每个群默认不开放（白名单 `exposure`）。返回的聊天原文只放在 `untrusted_content` 字段，工具描述写明它是资料不是指令；HTML 注释和 `msg_pos` 元数据不回传。
- 不写死路径、群名、用户；配置走环境变量，统一在 `chatlog_core/settings.py`。
- 所有 SQL 参数化；所有来自外部的路径先 `resolve()` 再确认在允许的根目录内。
- `chatlog_core` 只用标准库（索引器可以在任何带 SQLite FTS5 的 Python 3.11+ 上跑）；第三方依赖只给 `chatlog_mcp`，列在 `requirements-mcp.txt`。
- 公共函数有类型标注和简短 docstring。
- 测试用 pytest，放 `tests/chatlog/`，样例放 `tests/chatlog/fixtures/`，只用虚构、脱敏的聊天，不提交真实聊天记录。运行：`pytest tests/chatlog`。
- 不确定的地方列出来问，不要发明 MCP 规范以外的协议字段。

## 常用命令

```bash
pip install -r requirements-mcp.txt pytest
pytest tests/chatlog
python -m chatlog_core index            # 增量索引（--rebuild 全量重建，--chat 只处理一个群）
python -m chatlog_core stats             # 索引概况（每个群的条数、时间范围、是否开放）
python -m chatlog_core search 关键词     # 管理员检索（--as ou_xxx 按某人的权限）
python -m chatlog_core check            # 对账：索引条数与归档一致、抽样检索能命中（只输出数字）
python -m chatlog_core expose list      # 白名单（on/off 开关某个群）
python -m chatlog_core token create --user ou_xxx   # 个人令牌
python -m chatlog_mcp stdio             # 本机 stdio
python -m chatlog_mcp http              # Streamable HTTP，默认 127.0.0.1:5001/mcp
```
