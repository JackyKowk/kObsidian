# API 参考

基础地址：`http://127.0.0.1:8989`
鉴权：管理界面用 `kobs_session` Cookie；脚本 / Agent 用 `Authorization: Bearer <api_key>`。
除 `login` / `health` 外全部需要鉴权；标注 **管理员** 的接口额外要求 `role=admin`。

错误格式统一：

```json
{ "error": "无权写入该目录", "code": "forbidden" }
```

| HTTP | code | 含义 |
| --- | --- | --- |
| 400 | bad_request / bad_path / bad_type | 参数或路径非法 |
| 401 | unauthorized / invalid_credentials | 未登录 / 口令错 |
| 403 | forbidden / suspended | 无权限 / 服务已暂停 |
| 404 | not_found | 用户 / Vault / 文件不存在 |
| 409 | conflict | 重名 / 已存在 / 最后一个管理员 |
| 413 | too_large | 超过 8MB |
| 422 | invalid_request | 请求体字段缺失或类型错误 |
| 429 | locked | 登录失败过多 |

> 面向第三方开发者的调用手册（32 位 Key、读写详解、SDK、Node 示例、排错）见 [`CLIENT_API.md`](CLIENT_API.md)。

---

## 健康与元信息

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/health` | 存活、版本、Vault 数、守护状态、Git 后端 |
| GET | `/api/v1/meta` | 前端引导信息（Vault 列表、角色、默认库） |
| GET | `/openapi.json` | FastAPI 自动生成的完整 OpenAPI |

## 认证

```bash
# 登录（写入 HttpOnly Cookie，同时返回 token 供脚本用）
curl -X POST /api/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"kobs-admin"}'
# → {"expires_in":43200,"user":{...}}
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/auth/login` | 登录 |
| POST | `/api/v1/auth/logout` | 退出（清 Cookie） |
| GET | `/api/v1/auth/me` | 当前身份 + 我的规则 + 虚拟根 |
| POST | `/api/v1/auth/password` | 改自己的口令 `{old_password,new_password}` |

## 概览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/overview` | 库列表与状态、用户计数、未解决问题；管理员额外含守护任务、AI 队列、24h 审计数 |

## 用户（管理员）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/users` | 用户列表（含规则） |
| GET | `/api/v1/users/{id}` | 单个用户 |
| POST | `/api/v1/users` | 建用户 `{username,password,role,display_name,root_vault,note,rules?}` |
| PATCH | `/api/v1/users/{id}` | 改资料/角色/状态/虚拟根 |
| DELETE | `/api/v1/users/{id}` | 删用户（连带令牌、规则） |
| POST | `/api/v1/users/{id}/suspend` | `{suspended:true|false}` 暂停/恢复服务 |
| POST | `/api/v1/users/{id}/password` | 重置口令（强制下次登录修改） |
| GET | `/api/v1/users/{id}/rules` | 规则列表 |
| PUT | `/api/v1/users/{id}/rules` | 建/更新规则 `{vault_id,path_prefix,can_read,can_write}` |
| DELETE | `/api/v1/users/{id}/rules/{rule_id}` | 删规则 |
| GET/POST | `/api/v1/users/{id}/tokens` | 查看 / 签发 32 位 API Key（明文只返回一次） |
| POST | `/api/v1/users/{id}/tokens/rotate` | 轮换：作废该用户全部有效 Key 并签发新 Key |
| DELETE | `/api/v1/tokens/{token_id}` | 吊销 |

示例：让 `alice` 全库只读、仅 `/技术知识` 可写

```bash
curl -X POST /api/v1/users -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"username":"alice","password":"Abc12345","role":"editor","root_vault":"main",
       "rules":[{"vault_id":"main","path_prefix":"/","can_read":true,"can_write":false}]}'

curl -X PUT /api/v1/users/3/rules -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"vault_id":"main","path_prefix":"/技术知识","can_read":true,"can_write":true}'
```

## Vault 与文件

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/vaults` | 我可访问的库及状态 |
| GET | `/api/v1/vaults/{vault}/tree?depth=2` | 目录树（授权配置用） |
| GET | `/api/v1/vaults/{vault}/dir?path=/技术知识` | 目录内容（按权限过滤） |
| GET | `/api/v1/vaults/{vault}/file?path=/x.md` | 读笔记（含 tags/summary/can_write） |
| PUT | `/api/v1/vaults/{vault}/file` | 写笔记 `{path,content,mode=overwrite|append|create_only}` |
| DELETE | `/api/v1/vaults/{vault}/file?path=/x.md` | 删笔记 |
| POST | `/api/v1/vaults/{vault}/move` | `{from_path,to_path}` 移动/重命名 |
| POST | `/api/v1/vaults/{vault}/mkdir` | `{path}` 建目录 |
| POST | `/api/v1/vaults/{vault}/reindex?full=true` | 管理员：重建索引 |
| GET | `/api/v1/search?q=储能&vault=main&limit=20` | 全文检索（结果按 ACL 过滤） |

## 同步 / 维护 / AI（管理员）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/vaults/{vault}/git` | 仓库信息 + 最近提交 + 工作区状态 |
| POST | `/api/v1/vaults/{vault}/git/sync` | 提交 + 拉取 + 推送 |
| GET | `/api/v1/vaults/{vault}/issues?check=broken_links` | 问题清单 + 汇总 |
| POST | `/api/v1/vaults/{vault}/maintain` | 立即巡检 |
| GET | `/api/v1/maintenance` | 全部库未解决问题 |
| POST | `/api/v1/vaults/{vault}/ai/enqueue` | `{paths:[],missing:true}` 入队 |
| POST | `/api/v1/vaults/{vault}/ai/run?limit=5` | 立即处理一批 |
| GET | `/api/v1/jobs?status=pending` | 任务队列 |
| GET | `/api/v1/audit?limit=100&action=note` | 审计 |
| GET | `/api/v1/scheduler` | 守护任务状态 |
| POST | `/api/v1/scheduler/run/{task}` | 手动触发某任务（如 `maintenance`） |

## 统一任务入口（AI 编排）

对外只有这三个动词，读和写走同一个入口，具体走几个节点由服务端按预设方法自动判断：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/task` | `{instruction, vault_id?, path?, target_path?, content?, mode?}`；`mode` ∈ overwrite/append/create |
| GET | `/api/v1/task/{id}` | `{task_id, type, status, intent, nodes[], result}` |
| GET | `/api/v1/tasks?status=&limit=40` | 任务列表（非管理员仅自己） |
| POST | `/api/v1/task/{id}/decide` | `{decision: approve|reject, note}`（管理员，人工节点） |

`type` 判定：`read`/`search` 直接返回内容或结果（`task_id` 为 `null`）；`write`/`create`/`delete`/`move`/`reorganize` 进五节点，命中闸门时 `result.pending=true` 且 `result.pipeline.status=waiting_human`，必须管理员 `decide` 才落盘，`reject` 回滚。`decide` 对非待处理状态返回 `409`，编排引擎未初始化返回 `503`。缺正文 `400 missing_content`，缺路径 `400 missing_path`。

内部控制台接口 `/api/v1/console/pipeline/*`（stats/requests/retry/events/nodes）仅供管理界面，**全部 admin-only，不对外**；旧 `/api/v1/pipeline/*` 已下线（404）。

## 上层 AI 调度

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/agent/manifest` | 能力清单（端点、鉴权、租户、能力开关、工具 schema、事件规范） |
| POST | `/api/v1/agent/invoke` | `{tool,arguments,vault}` 统一调用 |
| GET | `/api/v1/agent/events?limit=50` | 管理员：最近事件回放 |

`invoke` 与 MCP `tools/call` 共用同一套工具与权限，返回：

```json
{ "ok": true, "tool": "read_note", "vault": "main", "data": { "path": "/欢迎.md", "content": "..." } }
```

失败时 `ok=false`，`data` 为 `{"error":"...","code":"forbidden"}`。

## MCP

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/mcp-server-obsidian` | JSON-RPC 2.0（单条或批量），返回 `Mcp-Session-Id` |
| GET | `/mcp-server-obsidian` | 传输提示；`Accept: text/event-stream` 返回 SSE endpoint 事件 |

支持的 RPC 方法：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`、`resources/list`（空）、`prompts/list`（空）。

## Webhook 事件

```
POST <orchestrator.webhook_url>
X-KObs-Event: note.updated
X-KObs-Timestamp: 1797949200
X-KObs-Signature: sha256=<hmac(secret, "<timestamp>.<body>")>
```

```json
{ "id":"1797949200123-a1b2c3", "kind":"note.updated", "at":1797949200.12,
  "actor":"alice", "vault_id":"main", "payload":{"path":"/技术知识/x.md"},
  "service":"kobsidian-manager", "version":"1.0.0" }
```
