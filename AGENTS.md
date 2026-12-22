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
- 每个群默认不开放（白名单 `exposure`）。接了 PM 助理的项目（`CHATLOG_PROJECTS_URL`）后，开放 = 本地 on ∪（随项目开放 − 本地 off），这条规则只在 `access.WhitelistPolicy.open_threads` 一处实现；项目数据过期（同步失败超过对方给的 ttl）时随项目开放的群一律按关闭算。`project` 参数只缩小范围，不存在的项目和没有可读群的项目回答一样，不列出全部项目名。返回的聊天原文只放在 `untrusted_content` 字段，工具描述写明它是资料不是指令；HTML 注释和 `msg_pos` 元数据不回传。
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
python -m chatlog_core expose list      # 白名单（on/off 开关某个群）；接了项目时也列随项目开放的群和原因
python -m chatlog_core projects         # 立即同步一次 PM 助理的项目登记并列出（需要 CHATLOG_PROJECTS_URL）
python -m chatlog_mcp stdio             # 本机 stdio（CHATLOG_LOCAL_OPEN_ID 指定以谁的身份查）
python -m chatlog_mcp http              # Streamable HTTP，默认 127.0.0.1:5001/mcp
uvicorn chatlog_mcp.app:app --port 5001 # 同上，由 uvicorn 直接加载
```

## 接入客户端（PM 助理个人密钥）

本服务不自己发令牌（原 `clg_` 个人令牌已取消，`tokens` 表由迁移 2 删除）。用户在 PM 助理网页右上角「个人密钥」生成 `pk_` 密钥，勾「聊天记录只读」；本服务把收到的 `pk_` 交给业务的 `/api/keys/check` 核对（`CHATLOG_KEY_CHECK_URL`、`CHATLOG_KEY_CHECK_SECRET` 必须同时配，后者与业务 `.env` 的 `KEY_CHECK_CLIENTS=chatlog-mcp:<同一把>` 一致），结果缓存 60 秒（拒绝的 10 秒），业务不通时一律拒绝。可见范围照旧：开放白名单 ∩ 这个人在 chatlogger 里的群。密钥放在环境变量里，不写进配置文件或仓库。

```bash
# Claude Code
claude mcp add --transport http chatlog https://<地址>/mcp --header "Authorization: Bearer $CHATLOG_KEY"
```

```toml
# Codex：~/.codex/config.toml
[mcp_servers.chatlog]
url = "https://<地址>/mcp"
bearer_token_env_var = "CHATLOG_KEY"
```

## OAuth（claude.ai 连接器）

设 `CHATLOG_OAUTH_ISSUER`（pm-assist Hub 的 issuer，如 `https://pm.tmhcorps.cn/hub`）后，服务同时接受 Hub 签发的 OAuth 访问令牌（JWT，ES256，`typ: at+jwt`，scope `chatlog:read`）。必配：

- `CHATLOG_PUBLIC_URL`：客户端访问的完整地址（如 `https://chatlog.example.com/mcp`），是令牌的 `aud` 和 OAuth 元数据里的 `resource`；
- `CHATLOG_OAUTH_ISSUER`：授权服务器 issuer；
- `CHATLOG_OAUTH_JWKS_URL`：可选，默认 `{issuer}/oauth/jwks`；
- `CHATLOG_OAUTH_AUDIENCE`：可选，默认等于 `CHATLOG_PUBLIC_URL`。

客户端（claude.ai 自定义连接器等）不需要预先知道授权服务器：未认证请求得到 401，`WWW-Authenticate` 里的 `resource_metadata` 指向本服务的受保护资源元数据（RFC 9728，`/.well-known/oauth-protected-resource/mcp`），其中 `authorization_servers` 列出 Hub，客户端据此走 RFC 8414 元数据完成登录。PM 助理个人密钥（`pk_`）照常可用。

Hub 的公钥缓存在内存里，5 分钟重取一次；令牌里的 `kid` 不认识时最多每分钟提前重取一次（防止伪造的 `kid` 让每个请求都去访问 Hub），重取失败时继续用已有的公钥。签名算法由公钥决定（ES256 或 RS256），不看令牌头里的 `alg`。

## 部署（样例，不随 chatlogger 自动启动）

`Dockerfile.mcp` 只打包 `chatlog_core/`、`chatlog_mcp/`；`chatlog-mcp.compose.yml` 与 chatlogger 的 `docker-compose.yml` 放在同一目录，只读挂载 `cache/`、`data/`，索引、白名单、令牌和审计在 `./mcp-state`，端口只绑本机，由 HTTPS 反向代理对外，`CHATLOG_PUBLIC_URL` 填客户端访问的完整地址。

## 按项目开放（PM 助理）

群和项目的对应只存在 PM 助理里（后台「项目」页的「群聊（chatlogger）」一节），本服务每 `CHATLOG_PROJECTS_INTERVAL` 秒（默认 60）把索引里的群清单 POST 给 `CHATLOG_PROJECTS_URL`（线上 `http://business:8000/api/chatlog/sync`，用 `CHATLOG_KEY_CHECK_SECRET` 认服务），请求只有群编号、群名、状态、配置人、最近消息时间、条数和本地开关，没有聊天正文；回复里是每个群登记的项目和是否随项目开放。PM 助理那边要同时满足：项目设置「对 AI 开放聊天记录」打开、群登记在这个项目下、群没在那边单独关掉。本地 `expose off` 永远优先。不配 `CHATLOG_PROJECTS_URL` 时和以前一样只看本地白名单，`project` 参数报错。

## 线上部署（2026-12-15 起）

- 地址 `https://pm.tmhcorps.cn/chatlog/mcp`，由 pm-assist 的网关转发到容器 `chatlog-mcp`，不单独开端口；登录走 pm-assist Hub。
- NAS 目录 `/volume2/docker/chatlog-mcp`（权限 700）：`compose.yaml`、`key_check.env`（0600，`CHATLOG_KEY_CHECK_SECRET`，与 pm-assist 业务 `.env` 的 `KEY_CHECK_CLIENTS` 里 `chatlog-mcp:` 后面那段一致，改一处要两处一起改）、`state/`（索引、白名单、审计）、`releases/<提交>/`（离线构建用的代码、锁定哈希的依赖和 `check.sh`）。只读挂载 chatlogger 的 `cache/`、`data/`，chatlogger 本体不受影响。
- 当前镜像 `chatlog-mcp:0996ed5`（2026-12-22 12:56 起，随 PM 助理 v1.27.0 上线：认 PM 助理的 `pk_` 个人密钥，经 `http://business:8000/api/keys/check` 核对；每分钟经 `CHATLOG_PROJECTS_URL` 同步群的项目登记。上一版 `dbeba0c`，回退在 pm-assist 发布目录 `releases/chat-projects-06696a6` 执行 `python3 hubstep.py mcp-rollback`）。新版本：组装 `releases/<提交>/`，跑 `check.sh`（构建、测试、用真实归档建临时索引对账），通过后改 `compose.yaml` 的镜像再 `docker-compose -p chatlog-mcp -f compose.yaml up -d`。
- 开放群（默认全部关闭，由用户决定开哪些）：`docker exec chatlog-mcp python -m chatlog_core expose on 群名或ID --note 原因`，`expose off` 关闭，`expose list` 查看，立即生效。
- `state/` 里的索引可以删掉重建；白名单和审计在 `chatlog_state.db`，不能重建。
- chatlogger 网页本身：NAS 上 `/volume2/docker/chatlogger` 是本仓库的检出（2026-12-22 起 `dbeba0c`），`docker-compose -f docker-compose.yml build` 后 `up -d` 更新；令牌向 Hub 取（`hub_config.json` 里 chatlogger 项 `tokens: "hub"`），登录经 Hub 单点登录。上一版镜像留作 `chatlogger:pre-auth-040488c`，回退用同一发布目录的 `python3 hubstep.py chatlogger-rollback`。

## 结果约定

- 工具结果的 `structuredContent` 放结构化数据（声明了 outputSchema）；`content` 放完整的可读文本（`chatlog_core/render.py`），聊天原文包在每次随机的 `<chat-text n="…">` 标记里，开头说明是资料不是指令。很多客户端只把 `content` 给模型，所以文本里不能只放摘要。
- 未开放、不存在、别人的群一律返回同一句「找不到这个会话，或它没有对你开放」，不区分。
- 正文按字数预算（`CHATLOG_MAX_CHARS`）分页，单条消息超过 `CHATLOG_MESSAGE_MAX_CHARS` 截断；翻页用 `next_cursor`，cursor 绑定查询条件，改了条件要从头查（每页条数可以变）。
