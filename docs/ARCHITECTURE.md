# 架构说明

## 1. 分层

```
                    ┌─────────────────────────────────────────────┐
   浏览器（管理台） │  kobs/web  (原生 JS SPA, Cookie 会话)        │
   AI Agent (MCP)   │  /mcp-server-obsidian  (JSON-RPC 2.0)       │
   上层 AI 调度     │  /api/v1/agent/{manifest,invoke} + Webhook  │
                    └───────────────────┬─────────────────────────┘
                                        │ FastAPI 路由 / 鉴权中间件
                    ┌───────────────────▼─────────────────────────┐
                    │  Service（业务层）                          │
                    │  用户 · ACL · 笔记读写 · 审计 · 令牌         │
                    └───┬───────────┬───────────┬─────────────────┘
                        │           │           │
             ┌──────────▼──┐ ┌──────▼─────┐ ┌───▼──────────┐
             │ VaultIndex  │ │  GitSync   │ │ Maintenance  │
             │ 扫描/解析/  │ │ (dulwich)  │ │  7 项检查    │
             │ FTS5 索引   │ │            │ │              │
             └──────┬──────┘ └──────┬─────┘ └───┬──────────┘
                    │               │           │
             ┌──────▼───────────────▼───────────▼──────┐   ┌──────────────┐
             │ SQLite (WAL): users/api_tokens/acl_rules│   │ Vault 目录    │
             │ notes/notes_fts/jobs/audit/issues ...   │   │ (.md 文件)    │
             └──────────────────────────────────────────┘   └──────────────┘
                    ▲
             ┌──────┴─────────┐
             │  Scheduler     │ git_sync / maintenance / ai_enrich /
             │ (后台线程)      │ index_watch / git_status
             └────────────────┘
```

## 2. 分层职责

| 层 | 模块 | 职责 | 不做什么 |
| --- | --- | --- | --- |
| 接入 | `api.py`、`mcp_server.py`、`agent_api.py` | 认证、参数校验、协议适配、错误码 | 不做权限判断 |
| 业务 | `service.py` | 权限判定、路径映射、笔记读写、审计 | 不直接拼 SQL 以外的 IO |
| 领域 | `vaults.py`、`git_sync.py`、`maintenance.py`、`ai_enrich.py`、`pipeline.py` | 索引、同步、巡检、AI 加工、五节点编排 | 不关心调用者是谁 |
| 存储 | `db.py` | SQLite schema、迁移、事务 | 不关心业务语义 |
| 基础 | `settings.py`、`security.py` | 配置、口令、令牌、路径沙箱 | — |

## 3. 一次读取的完整链路

1. `Authorization: Bearer kobs_...`（或 Cookie）→ `principal_of()`
2. `principal_from_api_key()`：查 `api_tokens.token_hash` → join `users` → 校验 `status == active`（**暂停即断路**）
3. `Service.read_note()`：
   1. `_vn()` 归一化虚拟路径（拒绝 `..`/盘符/NUL）
   2. `can(principal, vault, path, "read")`：取该用户在该库的规则，**最长前缀匹配**，未命中拒绝
   3. `vpath_to_fs()`：`realpath` 后必须位于 Vault 根内
   4. 读文件 + 解析 frontmatter（标题/标签/摘要）
   5. 写 `audit`
4. 返回 JSON（不含任何本机绝对路径）

## 4. 权限决策树

```
admin? ──是──> 允许
  │否
取 acl_rules(user_id, vault_id) ──空──> 拒绝
  │
按 path 做「目录前缀」匹配 → 取前缀最长的一条
  │
读请求 → can_read?  ;  写请求 → can_write?（写隐含读）
```

为什么用"最长前缀"而不是"白名单列表"：目录级授权天然是树状继承，最长前缀既表达继承又允许局部提权（全库只读 + 某目录可写）。

为什么默认拒绝：新增目录时不会因为"忘了配置"而意外放开；新用户默认只拿到管理员显式授予的那一条。

## 5. 索引设计

- 主键 `(vault_id, rel_path)`，增量判断 `mtime + size`；命中则跳过。
- FTS5 使用 **trigram** 分词：支持中英文**子串**检索（≥3 字符走 MATCH + bm25 排序）；2 字符等短查询走 `LIKE` 兜底（`instr` 定位截图）。
- 早期 unicode61 版本在启动时自动迁移：删表 → 清 `notes` → 由启动索引重建，无需人工干预。
- 单文件上限 2MB（可配 `index.max_file_bytes`），正文只索引前 200k 字符。

## 6. 后台守护

`Scheduler` 是一个线程 + 任务表（`register_defaults` 注册）：

| 任务 | 默认周期 | 行为 |
| --- | --- | --- |
| `git_status` | 1 分钟 | 只读刷新工作区状态（界面"工作区已变更"） |
| `index_watch` | 5 分钟 | 增量索引（外部直接改文件也能被发现） |
| `git_sync` | 15 分钟 | 提交本地 → 快进拉取 → 推送 |
| `ai_enrich` | 30 分钟 | 消费 `jobs` 队列（先自动入队缺失摘要/标签的笔记） |
| `maintenance` | 60 分钟 | 巡检并落问题台账（未复现的自动 resolved） |

调度器可关闭（`KOBS_NO_SCHEDULER=1`）并用 `kobs daemon` 独立进程跑，实现"Web 与守护分离"。

## 7. MCP 会话

- `initialize` 生成 `Mcp-Session-Id`（内存，8 小时 TTL），会话内保存"当前 Vault"。
- `tools/call` 的库解析优先级：`arguments.vault` > 会话当前库 > 用户 `root_vault`。
- 会话与 `user_id` 绑定；用户被暂停时该用户全部会话被清理（`drop_user`）。
- 协议支持批量数组、`notifications/*`（返回 202 空体）、`ping`、`tools/list`、`tools/call`。

## 8. 事件流

```
业务动作（写笔记/同步/巡检/暂停）
   → EventBus.emit(kind, payload)
   → 内存环形缓冲（最近 200 条，供 /agent/events 回放）
   → 队列 → 工作线程 → HTTP POST(webhook) + HMAC 签名
```

投递失败不重试（内网场景，避免雪崩）；需要可靠投递时应改为外部 MQ。

## 9. 数据模型（精简）

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `users` | username, role, status, root_vault, password_hash | 角色 admin/editor/viewer/agent |
| `api_tokens` | user_id, token_hash, prefix, revoked | 只存摘要 |
| `acl_rules` | user_id, vault_id, path_prefix, can_read, can_write | 唯一键(user, vault, prefix) |
| `notes` | vault_id, rel_path, title, tags, summary, sha1 | 索引主表 |
| `notes_fts` | title, body, tags（trigram） | 全文检索 |
| `note_meta` | fm_ok, fm_error | frontmatter 健康度 |
| `vault_state` | last_index_at, last_sync_at, last_commit, note_count | 库状态 |
| `jobs` | kind, status, payload, result | AI 队列 |
| `maintenance_issues` | check_name, severity, detail, resolved | 问题台账，唯一键去重 |
| `audit` | ts, username, action, vault_id, rel_path, result | 审计 |
| `pipeline_requests` | kind, status, node, risk, score, plan, actor, decision | 编排请求，一次写入/重排一行 |
| `pipeline_steps` | request_id, seq, node, status, output, duration_ms | 五节点逐步产出，唯一键(request,node) |
| `pipeline_events` | request_id, node, level, message, ts | 编排事件流（同时推 webhook） |
| `kv` | key/value | 迁移标记、最近巡检摘要 |

## 10. 扩展点

| 需求 | 改哪里 |
| --- | --- |
| 换存储（Postgres） | `db.py`（SQL 方言）+ `vaults.py` 的 FTS 调用 |
| 换 AI provider | `ai_enrich.AIEnricher._openai_enrich`，或新增 provider 分支 |
| 多副本共享 MCP 会话 | `mcp_server.MCPSessionStore` 换 Redis 实现 |
| 新增维护检查 | `maintenance.run()` 里加分支 + 注册到 `maintenance.checks` |
| 新增 MCP 工具 | `mcp_server.TOOLS` 加 schema + `call_tool` 加分支（`agent_api.invoke` 自动继承） |
| 新增事件 | `agent_api.EVENT_KINDS` + 业务处 `events.emit(...)` |
| 更复杂调度 | `scheduler.add_task()` 支持任意 callable |
| 替换某个子 Agent 的实现 | `pipeline.py` 的 `_node_retrieve/_node_analyze/_node_execute/_node_review/_node_human`，签名 `(req) -> (output, status)` |
| 换审核策略（接外部模型审稿） | `_node_review` 内调用外部评分服务，写回 `score/verdict/issues` |
| 把人工节点接到外部审批系统 | `Pipeline.decide()` 改为回调审批 API，`human` 节点 `status=blocked` 期间保持等签 |

## 11. 写入闸门（统一入口 + 五节点编排）

```
POST /api/v1/task {instruction}
  → task.parse_intent(instruction)          # 规则 NLU：action / path / content / query
  → TaskGateway.invoke
       read  → service.read_note             # 直接返回，无任务号
       search→ service.search
       write/create/delete/move/reorganize
              → Service.write_note / delete_note / move_note
                → pipeline_gate(principal, action)   # 角色/动作/开关判定，admin 可 bypass
                → Pipeline.submit_*                  # 落 pipeline_requests，status=running
                → run(id) 依次执行
                     retrieve → analyze → execute → review → human
                → auto（低风险+审核过）→ 自动放行，status=auto_approved
                  否则 → status=waiting_human，等 POST /api/v1/task/{id}/decide
                → approve: 按 kind 落盘（write/move/delete/reorganize），status=approved
                   reject : _rollback(before) 还原，status=rejected
```

`execute` 节点负责算 diff 与备份 `before`；真正落盘只发生在「auto 且低风险」或「人工 approve」两处，所以驳回一定可回滚。
