# kObsidian · 远程调用 API 手册

面向**第三方开发者**：用一把 32 位 API Key，从自己的工具（自研脚本、RAG 流水线、内部平台、AI Agent）远程读写知识库。

- 基础地址：`http://127.0.0.1:8989`（以 `config.yaml` 的 `server.base_url` 为准）
- 协议：HTTP + JSON，字符集 UTF-8
- 鉴权：`Authorization: Bearer <32 位 API Key>`
- 机器可读的完整定义：`GET /openapi.json`（Swagger）、`GET /api/v1/agent/manifest`（AI 调度自描述）

---

## 1. API Key

### 1.1 形态

```
kobs_ + 27 位大小写字母/数字   →  总长恒为 32 位
例：kobs_xxxx…xxxx（此处为占位示意，真实密钥由服务端签发，请勿自行编造）
```

- 定长 32 位、只含字母数字与下划线，可直接塞进任何工具的配置项（无需转义）。
- 熵约 160 bit，服务端**只存 SHA-256 摘要**，数据库泄露也无法还原明文。
- 明文仅在「创建用户 / 签发 / 轮换」时返回**一次**，关闭后不可再查看。
- 每个用户可以有多个 Key（用途可分：`rag`、`mcp`、`bi-report`…），也可随时吊销。

### 1.2 三种获取方式

| 场景 | 操作 |
| --- | --- |
| 新建用户 | 管理界面「用户与权限 → + 新建用户」；或 `POST /api/v1/users` —— **自动附带一把 Key 并弹出一次明文** |
| 已有用户补发 | 界面用户抽屉「签发密钥 / 轮换密钥」；CLI `kobs token create --user <name>` / `kobs token rotate --user <name>` |
| 批量补发 | CLI `kobs token ensure` —— 给所有还没有有效 Key 的活跃用户各发一把，并写入 `data/keys/<username>.key` |

![密钥签发](screenshots/05-API密钥签发.png)

CLI 侧举例：

```powershell
.\.venv\Scripts\python.exe -m kobs.cli user add rag-bot --password 'Abc12345' --role agent --vault main
# 输出会打印：API Key（32 位，仅显示一次）：kobs_...
.\.venv\Scripts\python.exe -m kobs.cli token list
.\.venv\Scripts\python.exe -m kobs.cli token rotate --user rag-bot
```

### 1.3 Key 与权限的关系

Key **不携带**任何权限，它只标识「是谁」。真正的读写判断实时取自该用户的：

1. `status`：`suspended` 时所有请求立即 `403 suspended`（无需等缓存过期）；
2. 目录 ACL：`(vault, 目录前缀, 读, 写)`，**最长前缀匹配，未命中即拒绝**，写隐含读；
3. `admin` 角色不受 ACL 限制。

所以「暂停某人服务」「收回某个目录写权限」都是**秒级生效**，不需要重新发 Key。

### 1.4 安全建议

- Key 等同于该用户的密码，只放服务端配置/环境变量，不要写进前端代码或提交到 Git。
- 一台机器一个用途发一把 Key，出问题可单独吊销（`DELETE /api/v1/tokens/{id}`），不影响其他调用方。
- 定期 `轮换`：轮换会**立即作废该用户此前所有有效 Key**，旧调用方马上 401。

---

## 2. 统一约定

### 2.1 虚拟路径

所有路径都是**虚拟路径**，从某个 Vault 的根开始，形如 `/技术知识/并网标准.md`：

- 永远不出现盘符、`\\`、本机真实目录 —— 调用方（含 AI）无法据此推断服务器磁盘结构。
- 自动归一化：`a\b` → `/a/b`，多余斜杠与 `./` 会被收敛，末尾 `/` 去掉。
- 含 `..` 的路径、绝对盘符路径、含 NUL 的路径一律 `400 bad_path`（不做静默纠正）。
- 路径中的中文直接按 UTF-8 传输；放在 URL 里时记得 `encodeURIComponent` / `urlencode`。

### 2.2 省略 vault

`{vault_id}` 可以传 `main` 这类真实库 id；若不想关心库，用**该用户的虚拟根**：省略参数、或先调 `GET /api/v1/auth/me` 读 `root.vault_id`。

### 2.3 统一错误体

所有失败都是同一种 JSON，按 `code` 分支处理最稳：

```json
{ "error": "无权写入该目录", "code": "forbidden" }
```

| HTTP | code | 含义 | 调用方该怎么做 |
| --- | --- | --- | --- |
| 400 | `bad_request` / `bad_path` / `bad_type` | 参数不合法、路径越界、扩展名不允许 | 修参数，不要重试 |
| 401 | `unauthorized` | 缺 Key / Key 无效 / 已吊销 / 已轮换 | 换 Key，不要重试 |
| 403 | `forbidden` / `suspended` | 无该目录权限 / 账号被暂停 | 找管理员开权限或恢复服务 |
| 404 | `not_found` | 笔记或 Vault 不存在 | 先 `list_dir` 确认 |
| 409 | `conflict` | `create_only` 模式下文件已存在 | 改用 overwrite 或换名 |
| 413 | `too_large` | 单篇超 8MB | 拆分 |
| 422 | `invalid_request` | 请求体字段缺失/类型错 | 修字段 |
| 500 | `io_error` / `server_error` | 服务端 IO 或内部错误 | 退避重试，持续失败看日志 |

### 2.4 限制

| 项 | 限制 |
| --- | --- |
| 单篇写入 | 8 MB（UTF-8 字节数） |
| 可写扩展名 | `.md` `.markdown` `.txt` `.canvas` |
| 索引单文件 | 2 MB（超出可读写但不进全文索引） |
| 检索返回 | `limit` 默认 20，上限 100 |
| 限流 | 无（内网部署，需要时在网关层加） |

---

## 3. 端点速查

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/v1/auth/me` | 我是谁：身份、角色、默认 Vault、ACL 规则 |
| GET | `/api/v1/vaults` | 我可见的 Vault 列表 |
| GET | `/api/v1/vaults/{vault}/tree?depth=2` | 目录树（1–5 层） |
| GET | `/api/v1/vaults/{vault}/dir?path=/` | 列目录（带 can_read/can_write） |
| GET | `/api/v1/vaults/{vault}/file?path=/a.md` | 读单篇 |
| PUT | `/api/v1/vaults/{vault}/file` | 写单篇（overwrite / append / create_only） |
| DELETE | `/api/v1/vaults/{vault}/file?path=/a.md` | 删单篇（进回收站语义：直接删除） |
| POST | `/api/v1/vaults/{vault}/move` | 重命名 / 移动 |
| POST | `/api/v1/vaults/{vault}/mkdir` | 建目录 |
| GET | `/api/v1/search?q=&vault=&limit=` | 全文检索 |
| GET | `/api/v1/vaults/{vault}/issues` | 维护巡检问题 |
| GET | `/api/v1/agent/manifest` | 服务自描述（端点/能力/工具 schema） |
| POST | `/api/v1/agent/invoke` | 统一工具调用（与 MCP 同一套工具与权限） |
| POST | `/api/v1/task` | **统一入口**：一句自然语言，读直接返回、写/删/移/整理自动进五节点 |
| GET | `/api/v1/task/{id}` · `/api/v1/tasks` | 任务进度与列表 |
| POST | `/api/v1/task/{id}/decide` | 人工节点批准/驳回（仅 admin） |
| GET | `/api/v1/users` `/tokens` 等 | 管理类接口，仅 admin |

管理类接口（用户、ACL、密钥、Git、索引重建、审计、调度）需要 `admin` 角色，细节见 `docs/API.md`；本文只讲**调用方常用**的读写链路。

---

## 4. 读写详解

### 4.1 读单篇

```bash
curl -s "$BASE/api/v1/vaults/main/file?path=%2F%E6%AC%A2%E8%BF%8E.md" \
  -H "Authorization: Bearer $KOBS_API_KEY"
```

```json
{
  "vault_id": "main", "path": "/欢迎.md", "name": "欢迎.md",
  "content": "这是你的新 *仓库*。\n\n写点笔记 …",
  "size": 223, "mtime": 1797935306.28, "sha1": "062378c5…",
  "title": "欢迎", "tags": [], "summary": "这是你的新 仓库 。…",
  "can_write": true
}
```

- `content` 是**原始 Markdown**（含 frontmatter），可直接落盘或送进 LLM。
- `title` / `tags` / `summary` 是解析结果，省得调用方自己再解一遍 YAML。
- `sha1` 可用于增量同步时判断内容是否变化。

### 4.2 写单篇

```bash
curl -s -X PUT "$BASE/api/v1/vaults/main/file" \
  -H "Authorization: Bearer $KOBS_API_KEY" -H 'Content-Type: application/json' \
  -d '{"path":"/技术知识/并网标准.md","content":"---\ntags: [光伏]\n---\n\n# 并网标准\n","mode":"overwrite"}'
```

```json
{ "vault_id": "main", "path": "/技术知识/并网标准.md", "created": false, "size": 61 }
```

`mode`：

| 值 | 行为 |
| --- | --- |
| `overwrite`（默认） | 整篇替换；不存在则新建（父目录自动创建） |
| `append` | 存在则追加到末尾，不存在则新建 |
| `create_only` | 只允许新建，已存在返回 `409 conflict` —— 适合「生成新笔记」防覆盖 |

写入成功后服务端会**立即重建该篇的索引并记审计**，所以紧接着 `search` 就能命中。

> **注意：写入可能被编排流程接管。** 服务端开启了五节点编排（检索→分析→执行→审核→人工）时，非管理员身份的写入会先进入流水线，返回变成：
>
> ```json
> {"pending": true, "path": "/技术知识/并网标准.md",
>  "pipeline": {"id": 7, "status": "auto_approved", "risk": "low", "score": 88,
>               "needs_human": false, "steps": [{"node": "retrieve", "status": "done"}, …]}}
> ```
>
> - `status=auto_approved|approved` → 内容已落盘，可继续读。
> - `status=waiting_human` → **还没落盘**，等管理员在「AI 编排」里批准；客户端应提示「已提交审核」而不是当作写入成功。
> - 更省心的做法是直接用第 4.7 节的**统一入口** `/api/v1/task`，返回里的 `status` 已经把这两种情况说清楚了。

### 4.7 统一任务入口（推荐：读和写都走这一个口）

不想记一堆端点就用它——一句自然语言，服务端自己判断该不该进五节点：

```bash
# 读：直接拿正文，没有任务号
curl -s -X POST "$BASE/api/v1/task" -H "Authorization: Bearer $KOBS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"instruction":"读一下 /技术知识/并网标准.md"}'

# 写：自动进 检索→分析→执行→审核→人工
curl -s -X POST "$BASE/api/v1/task" -H "Authorization: Bearer $KOBS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"instruction":"更新 /技术知识/并网标准.md 的验收段落","content":"---\ntags:[并网]\n---\n\n# 并网标准\n…"}'
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/task` | `{instruction, vault_id?, path?, target_path?, content?, mode?}` |
| GET | `/api/v1/task/{id}` | 任务进度（`status` + `nodes[]` + `result.pipeline`） |
| GET | `/api/v1/tasks?limit=20` | 我的任务（管理员可看全部） |
| POST | `/api/v1/task/{id}/decide` | 人工节点 `{decision: approve\|reject}`，**仅管理员**（第三方 403） |

```json
{"task_id": 21, "type": "write", "status": "waiting_human",
 "message": "已提交审核，等待人工处理（风险 medium，审核 96 分）",
 "intent": {"action": "write", "path": "/技术知识/并网标准.md", "confidence": 0.9},
 "nodes": [{"node": "retrieve", "label": "检索子 Agent", "status": "done", "summary": "围绕『并网标准』召回 3 条证据"}, …],
 "result": {"pending": true, "pipeline": {"id": 21, "risk": "medium", "score": 96, "diff": {"added": 12, "removed": 4}}}}
```

- `type`：`read | search | write | create | delete | move | reorganize`；读/检索 `task_id` 为 `null`（`done`）。
- `status`：`done / running / waiting_human / auto_approved / approved / rejected / failed`。
- 错误码：缺正文 `400 missing_content`，缺路径 `400 missing_path`；重复决策 `409`。

推荐集成姿势：写入返回 `waiting_human` → 轮询 `GET /api/v1/task/{id}`（或订阅 `pipeline.decided` webhook）→ `approved` 才算落地；`rejected` 时按 `decision_note` 向用户解释。内部控制台接口 `/api/v1/console/pipeline/*` 只给管理界面用，第三方调会 403。

### 4.3 列目录 / 树

```bash
curl -s "$BASE/api/v1/vaults/main/dir?path=/" -H "Authorization: Bearer $KOBS_API_KEY"
```

```json
{"vault_id":"main","path":"/","entries":[
  {"name":"技术知识","path":"/技术知识","type":"dir","size":0,"mtime":…,"can_read":true,"can_write":true},
  {"name":"欢迎.md","path":"/欢迎.md","type":"file","size":223,"mtime":…,"can_read":true,"can_write":false}]}
```

`can_write=false` 的条目可以列出来但写会 403 —— UI 和工具都应据此置灰/跳过，而不是先试再报错。

### 4.4 检索

```bash
curl -s "$BASE/api/v1/search?q=%E5%82%A8%E8%83%BD&limit=10" -H "Authorization: Bearer $KOBS_API_KEY"
```

```json
{"results":[{"vault_id":"main","path":"/技术知识/储能.md","title":"储能","snippet":"…命中片段…","score":0.0}]}
```

- 底层 SQLite FTS5 + **trigram** 分词，**中文子串**可搜（「储能」能命中「电化学储能系统」）。
- 查询长度 < 3 字符时自动退化为 `LIKE`/`instr` 兜底，所以两字中文也能搜到。
- `snippet` 已带命中上下文，可直接给 LLM 当前置摘要。

### 4.5 巡检

```bash
curl -s "$BASE/api/v1/vaults/main/issues?check=broken_links" -H "Authorization: Bearer $KOBS_API_KEY"
```

返回 `issues[]{rel_path, check_name, severity, detail}` 与 `summary{by_check, by_severity, total}`。检查项：`broken_links`、`orphan`、`duplicate_title`、`untagged`、`missing_frontmatter`、`empty_note`。

### 4.6 工具式调用（给 Agent 用）

不便逐个端点拼 URL 时，用统一入口：

```bash
curl -s -X POST "$BASE/api/v1/agent/invoke" \
  -H "Authorization: Bearer $KOBS_API_KEY" -H 'Content-Type: application/json' \
  -d '{"tool":"search","arguments":{"query":"储能","limit":5}}'
```

```json
{"ok":true,"tool":"search","vault":"main","data":{"results":[…]}}
```

`tool` 与 MCP 工具名完全一致（`list_vaults`、`switch_vault`、`vault_overview`、`list_dir`、`search`、`read_note`、`write_note`、`create_note`、`delete_note`、`move_note`、`note_meta`、`maintenance_issues`），schema 见 `GET /api/v1/agent/manifest` 的 `tools` 字段。

---

## 5. 三种接入姿势，选一个就行

| 方式 | 适合 | 入口 |
| --- | --- | --- |
| **REST**（本文） | 自研脚本、后端服务、定时任务、BI | `/api/v1/...` |
| **MCP** | Claude / 各类支持 MCP 的 Agent 客户端 | `POST /mcp-server-obsidian`（Streamable HTTP JSON-RPC 2.0，同一把 Key） |
| **agent/invoke** | 上层 AI 调度器统一编排、按工具名调用 | `POST /api/v1/agent/invoke` |

三者共用同一套 Key、同一套权限、同一套审计，只是包装不同。MCP 细节见 `README.md` 的「MCP 接入」章节。

---

## 6. Python：直接用现成客户端

`examples/kobs_client.py` 是零依赖（只用标准库）的封装，拷进你的项目即可：

```python
from kobs_client import KobsClient, KobsError

kb = KobsClient("http://127.0.0.1:8989", api_key=os.environ["KOBS_API_KEY"])

kb.me()                                  # 身份与默认库
kb.list_dir("/技术知识")                  # 列目录
kb.read("/技术知识/并网标准.md")["content"] # 读
kb.write("/技术知识/新笔记.md", "---\ntags: [x]\n---\n\n# 新\n", mode="create_only")
kb.append("/技术知识/新笔记.md", "\n补充一句。\n")
kb.search("储能", limit=5)["results"]
kb.move("/技术知识/新笔记.md", "/业务知识/归档.md")
kb.delete("/业务知识/归档.md")
kb.invoke("maintenance_issues", {})      # 工具式调用

# 统一入口（推荐）：一句自然语言，读/写/删/移都由服务端决定走哪条路
kb.task("读一下 /技术知识/并网标准.md")                       # type=read，直接给正文
kb.task("把 /技术知识/并网标准.md 的验收段落补一条 24 小时复测",
        content="---\ntags: [并网]\n---\n\n# 并网标准\n\n- 24 小时内完成复测\n")
kb.tasks(limit=10)                       # 我的任务列表
kb.task_wait(21, timeout=120)            # 等人工批准：approved / rejected
kb.reorganize("/技术知识", note="检查结构")  # 内部就是 task("重新编排 …")
```

需要精确控制正文、担心 NLU 抓不准时，可继续用 `kb.write/append/delete/move`（同样会被闸门接管，返回 `pending` + `pipeline`），再 `kb.task_wait(res["pipeline"]["id"])` 等人工结论。

完整的可运行示例：`examples/demo_usage.py`（会建一篇样例、读写、检索、删除，跑完不留垃圾）：

```powershell
$env:KOBS_API_KEY="kobs_你的32位密钥"
$env:KOBS_BASE_URL="http://127.0.0.1:8989"
.\.venv\Scripts\python.exe examples\demo_usage.py
```

## 7. Node.js / 浏览器外调用示例

```js
const BASE = 'http://127.0.0.1:8989';
const KEY = process.env.KOBS_API_KEY;

const api = async (path, init = {}) => {
  const res = await fetch(BASE + path, {
    ...init,
    headers: { Authorization: `Bearer ${KEY}`, 'Content-Type': 'application/json', ...(init.headers || {}) },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(data.error || res.statusText), { status: res.status, code: data.code });
  return data;
};

const note = await api(`/api/v1/vaults/main/file?path=${encodeURIComponent('/欢迎.md')}`);
console.log(note.title, note.content.length);

await api('/api/v1/vaults/main/file', {
  method: 'PUT',
  body: JSON.stringify({ path: '/技术知识/来自Node.md', content: '# 来自 Node\n', mode: 'overwrite' }),
});
```

---

## 8. 典型集成场景

**RAG 灌库**：`GET /api/v1/vaults` → 逐库 `GET /tree?depth=5` → 对每个 `.md` 调 `GET /file` 取 `content`+`sha1`，按 `sha1` 增量更新向量库；删除靠对比本地清单与服务端 `path` 集合。

**AI 写回（人工复核前）**：用 `agent` 角色账号 + 只授予 `/草稿` 目录写权限的 Key，AI 只往草稿区写；审核通过后由人工或管理员用 `move` 挪到正式目录 —— 权限模型天然把「AI 写入」和「正式内容」隔开。

**对外只读门户**：发一把只读 Key（用户 `viewer` 角色、ACL 全库只读），前端走自己的后端代理，Key 不落到浏览器。

**监控/日报**：定时调 `/issues` 与 `/overview`，把坏链、孤儿笔记数量推给群机器人。

---

## 9. 排错

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `401 unauthorized` | Key 打错/被吊销/被轮换 | `kobs token list` 核对；重新签发 |
| `403 suspended` | 账号被暂停服务 | 管理员在界面「恢复服务」 |
| `403 forbidden` | 该目录没写权限 | 让管理员在「目录权限」加规则；注意**最长前缀**优先，子目录单独授权才生效 |
| `400 bad_path` | 路径含 `..`、盘符或 NUL | 用虚拟路径，从 `/` 起 |
| `400 bad_type` | 后缀不在允许列表 | 只能用 `.md/.markdown/.txt/.canvas` |
| `413 too_large` | 单篇 > 8MB | 拆分 |
| `404 not_found` | 笔记不存在或不在你的可见范围 | 先 `list_dir` 确认 |
| 中文路径 404 | URL 未编码 | `encodeURIComponent` / `urllib.parse.quote` |
| 写入成功但搜不到 | 内容 < 3 字符或文件 > 2MB 未进索引 | 属预期；用 `list_dir`/`read` 直取 |

---

## 10. 兼容性

- 本文档对应服务版本 `1.0.0`；端点均在 `/api/v1` 下，未来破坏性变更会升 `/api/v2`。
- 新增字段属于向后兼容变更，调用方请忽略未知字段。
- 机器可读契约以 `GET /openapi.json` 与 `GET /api/v1/agent/manifest` 为准，可据此生成任意语言的客户端。
