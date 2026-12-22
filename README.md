# kObsidian

> 面向多 Vault（Obsidian 仓库）的知识库管理后台：Web 管理界面 + CLI + MCP 服务 + REST API + 五节点 AI 编排流水线。

[![License: kObsidian Non-SaaS](https://img.shields.io/badge/license-Non--SaaS%20Commercial-blue.svg)](LICENSE)
[![Python: 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](requirements.txt)
[![FastAPI](https://img.shields.io/badge/web-FastAPI-009688.svg)](https://fastapi.tiangolo.com/)

一个团队有多个 Obsidian 仓库，散落在不同目录；谁都能改、改了什么没人知道；
Git 同步靠手动；想让 AI 用起来，却不敢把整个磁盘交给它。kObsidian 把这些
收拢到一个带权限、审计、同步和审核闸门的后台服务里。

---

## 目录

- [功能一览](#功能一览)
- [界面预览](#界面预览)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [使用方式](#使用方式)
- [安全设计](#安全设计)
- [测试](#测试)
- [目录结构](#目录结构)
- [扩展与二次开发](#扩展与二次开发)
- [贡献指南](#贡献指南)
- [安全漏洞](#安全漏洞)
- [许可证](#许可证)

---

## 功能一览

| 模块 | 说明 |
| --- | --- |
| **多 Vault 管理** | 一个进程管理多个仓库，各自索引、校验、同步；界面只暴露 `vault_id` + 虚拟路径 |
| **用户与目录权限** | 内置用户体系；授权粒度到**目录前缀**（读 / 写分离）；每个用户有自己的“虚拟根” |
| **暂停服务** | 一键暂停某用户：登录态、API Key、MCP 会话**立即失效**；恢复即用 |
| **后台守护** | 定时增量索引、Git 提交/拉取/推送、维护巡检、AI 元数据队列 |
| **Git 同步** | 纯 Python（dulwich）实现，**不依赖本机 git**；自动初始化、提交、快进拉取、推送 |
| **自动维护** | 坏链、孤儿笔记、空笔记、重复标题、frontmatter 缺失/错误、无标签、长期未更新 |
| **AI 元数据** | 摘要 / 标签 / 别名；默认离线启发式，可切换任意 OpenAI 兼容端点；可选写回 frontmatter |
| **CLI** | `kobs` 命令行：初始化、索引、同步、巡检、用户、密钥、守护 |
| **MCP 服务** | `/mcp-server-obsidian`，12 个工具，支持切换 Vault、按库读写，供 AI Agent 使用 |
| **上层调度对接** | `/api/v1/agent/manifest` 能力清单 + `/api/v1/agent/invoke` 统一调用 + Webhook 事件（HMAC 签名） |
| **五节点编排** | 写入/重排必经「检索 → 分析 → 执行 → 审核 → 人工」；风险分级、审核评分、批准才落盘、驳回可回滚 |

界面语言为中文，深色主题，无构建步骤（原生 JS）。

## 界面预览

| 概览 | 用户与目录权限 |
| --- | --- |
| ![概览](docs/screenshots/01-概览.png) | ![权限](docs/screenshots/02-用户与目录权限.png) |

| 同步与索引 | 维护巡检 |
| --- | --- |
| ![同步](docs/screenshots/03-同步与索引.png) | ![巡检](docs/screenshots/04-维护巡检.png) |

| 每用户 32 位 API Key（明文只显示一次） | AI 编排看板（五节点） |
| --- | --- |
| ![密钥](docs/screenshots/05-API密钥签发.png) | ![编排](docs/screenshots/06-AI编排看板.png) |

## 环境要求

- Python **3.11+**
- 依赖见 [`requirements.txt`](requirements.txt)（FastAPI、Uvicorn、Pydantic、PyYAML、dulwich、httpx）
- Git 同步走 dulwich，**不需要在本机安装 git 命令行**；如需 SSH 远端，需额外配置 dulwich 的密钥处理

## 快速开始

```powershell
# 1. 克隆仓库
git clone <your-repo-url> kObsidian
cd kObsidian

# 2. 创建虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 3. 复制示例配置并按需修改（登记你的 Vault 目录）
copy config.example.yaml config.yaml

# 4. 初始化数据库与管理员
.\.venv\Scripts\python.exe -m kobs.cli init

# 5. 启动（管理界面 + API + 后台守护）
.\.venv\Scripts\python.exe -m kobs.cli serve
```

Windows 下也可直接双击 `start-manager.cmd`，它会自动完成上述步骤。

打开 <http://127.0.0.1:8989> ，默认管理员 `admin` / `kobs-admin`，
**请第一时间在「账号设置」修改初始口令**。首次启动会为 `config.yaml`
中登记的所有 Vault 建立索引。

## 配置说明

所有配置项见 [`config.example.yaml`](config.example.yaml)，关键块：

- `server`：监听地址、端口、对外 `base_url`、跨域白名单
- `admin`：首次启动创建的内置管理员（登录后立即改密）
- `auth`：会话时长、API Key 前缀、失败锁定策略
- `index`：纳入索引的扩展名、排除目录、单文件上限
- `git`：提交作者、自动提交/拉取/推送、周期、默认分支
- `maintenance`：巡检开关、周期、陈旧天数、检查项
- `ai`：provider（离线启发式 / OpenAI 兼容）、模型、写回开关
- `orchestrator`：Webhook 地址与签名密钥环境变量
- `pipeline`：五节点编排闸门模式（auto / strict / off）、风险阈值、审核分数线
- `vaults`：登记的 Vault 列表（`path` 为本机真实路径，仅服务端使用，界面与 API 不回显）

环境变量可覆盖配置：`KOBS_PORT`、`KOBS_HOST`、`KOBS_DATA_DIR`、
`KOBS_BASE_URL`；AI Key、Webhook 签名密钥通过 `KOBS_AI_KEY`、
`KOBS_WEBHOOK_SECRET`、`KOBS_SECRET` 注入，不要写进配置文件或提交到 Git。

## 使用方式

- **Web 管理台**：浏览器访问 `server.base_url`，完成用户、权限、密钥、同步、巡检、编排审批。
- **命令行**：CLI 速查见下方 [CLI 速查](#cli-速查)，完整命令行参数 `python -m kobs.cli --help`。
- **REST / MCP 接入**：远程读写 API 手册见 [`docs/CLIENT_API.md`](docs/CLIENT_API.md)，
  完整 REST 清单见 [`docs/API.md`](docs/API.md)，架构说明见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。
- **零依赖客户端**：[`examples/kobs_client.py`](examples/kobs_client.py)，可运行示例见
  [`examples/demo_usage.py`](examples/demo_usage.py)。

### CLI 速查

| 命令 | 作用 |
| --- | --- |
| `kobs init` | 生成 config.yaml、建库、建管理员 |
| `kobs serve [--port 8989] [--no-scheduler]` | 启动 HTTP 服务（含后台守护） |
| `kobs daemon` | 只跑后台守护，适合与 Web 分进程部署 |
| `kobs vault list` | 查看已登记 Vault（笔记数、索引状态、是否配置远端） |
| `kobs index [--vault main] [--full]` | 增量 / 全量重建索引 |
| `kobs sync [--vault main] [--no-push]` | 提交 + 拉取 + 推送 |
| `kobs maintain [--vault main]` | 跑一遍健康检查 |
| `kobs ai run --limit 10` / `ai enqueue` / `ai status` | AI 元数据队列 |
| `kobs user add alice --role viewer --vault main` | 建用户（默认授权根目录只读） |
| `kobs user grant alice --vault main --path /技术知识 --write` | 授权到子目录 |
| `kobs user suspend alice` / `resume` | 暂停 / 恢复服务 |
| `kobs token create --user rag-bot --name rag` | 签发 32 位 API Key（只显示一次） |
| `kobs token rotate --user rag-bot` | 轮换：作废旧 Key，发新的 |
| `kobs token list` / `revoke --id N` | 查看 / 吊销 |
| `kobs status` | 概览 |

## 安全设计

- **口令**：PBKDF2-HMAC-SHA256 / 240k 迭代 / 随机盐；连续失败 8 次锁定 10 分钟。
- **会话**：HMAC-SHA256 签名 + 过期时间，`HttpOnly` Cookie；不落服务端会话表。
- **API Key**：只存 SHA-256 摘要；明文仅在签发时出现一次；可单独吊销。
- **路径沙箱**：外部输入先归一化为虚拟路径，拒绝 `..`、盘符、NUL，再 `realpath`
  校验必须落在 Vault 根内（防符号链接逃逸）。
- **信息暴露**：界面与 API 从不返回本机真实路径；`manifest` 也只给 `vault_id`/别名。
- **审计**：读写、权限变更、登录、同步、巡检、暂停均入库，带用户、IP、结果。
- **写保护**：单篇上限 8MB；仅允许 `.md/.markdown/.txt/.canvas`；不支持删除目录。

## 测试

```powershell
# 单元测试：沙箱、口令/令牌、Frontmatter、ACL 最长前缀、索引、维护、五节点编排
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v

# 端到端（先启动服务，再跑）
.\.venv\Scripts\python.exe tests\smoke_e2e.py
```

端到端覆盖：管理员登录 → 建用户 + 目录授权 → 签发 Key → MCP 握手/读写 →
只读目录越权被拒 → 暂停后 Key 立即 403 → 恢复 → manifest/invoke → 巡检 →
审计 → 编排闸门（pending / 转人工 / 批准落盘 / 驳回回滚）→ 清理。

## 目录结构

```
kObsidian/
├─ kobs/                  # 主程序包
│  ├─ settings.py         # 配置加载（YAML + 环境变量），Vault 注册表
│  ├─ db.py               # SQLite：用户/令牌/ACL/索引/任务/审计/维护问题 + FTS5(trigram)
│  ├─ security.py         # PBKDF2 口令、API Key、HMAC 会话、虚拟路径沙箱
│  ├─ vaults.py           # Frontmatter 解析、增量索引、全文检索、目录树
│  ├─ service.py          # 业务层：用户、ACL 最长前缀匹配、笔记读写、审计
│  ├─ git_sync.py         # dulwich 提交/拉取/推送、提交历史
│  ├─ maintenance.py      # 健康检查 + 问题台账（自动 resolve）
│  ├─ ai_enrich.py        # 摘要/标签生成（heuristic | openai 兼容），任务队列
│  ├─ mcp_server.py       # MCP JSON-RPC（tools/list、tools/call、会话内切换 Vault）
│  ├─ agent_api.py        # 能力清单、统一调用、事件总线 + Webhook 投递
│  ├─ scheduler.py        # 后台守护：git_sync / maintenance / ai_enrich / index_watch
│  ├─ pipeline.py         # 五节点编排流水线
│  ├─ api.py              # FastAPI 路由 + 静态界面 + MCP 端点
│  ├─ cli.py              # 命令行
│  └─ web/                # index.html / app.js / style.css / favicon.svg
├─ tests/                 # 单元测试 + 端到端联调
├─ examples/              # 零依赖客户端与可运行示例
├─ docs/                  # CLIENT_API / API / ARCHITECTURE 文档与截图
├─ scripts/               # Windows 开机自启注册脚本
├─ config.example.yaml    # 配置模板（复制为 config.yaml 后修改）
├─ requirements.txt
└─ start-manager.cmd
```

> `data/` 为运行时目录（SQLite 库、`secret.key`、日志、已签发 Key 文件），
> 由程序自动生成，**不纳入版本库**，备份时请连同各 Vault 目录一起保存。

## 扩展与二次开发

架构分层与数据模型见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)，常见扩展点：

| 需求 | 改哪里 |
| --- | --- |
| 换存储（Postgres） | `db.py`（SQL 方言）+ `vaults.py` 的 FTS 调用 |
| 换 AI provider | `ai_enrich.py` 的 provider 分支 |
| 多副本共享 MCP 会话 | `mcp_server.MCPSessionStore` 换 Redis 实现 |
| 新增维护检查 | `maintenance.run()` 加分支并注册到 `maintenance.checks` |
| 新增 MCP 工具 | `mcp_server.TOOLS` 加 schema + `call_tool` 加分支 |
| 替换某个子 Agent 实现 | `pipeline.py` 对应的 `_node_retrieve/_node_analyze/...` |

已知边界：

- 定位为单机单进程；多副本需自行替换会话/队列存储。
- Git 仅支持 HTTP(S)/本地路径远端；SSH 需额外配置 dulwich 密钥处理。
- AI 加工默认不写回笔记（`ai.write_back: false`），确认效果后再打开。
- 未内置 cron 表达式；按分钟周期运行，需要更复杂规则可扩展 `scheduler.add_task`。

## 贡献指南

欢迎 Issue 与 Pull Request。提交前请阅读 [`CONTRIBUTING.md`](CONTRIBUTING.md)：
先跑通单元测试，新功能补充对应测试，提交信息清晰说明动机与改动。

## 安全漏洞

如发现安全问题，请按 [`SECURITY.md`](SECURITY.md) 的方式私下联系维护者，
不要直接提交公开 Issue。

## 许可证

本项目采用 **kObsidian Non-SaaS Commercial License**：

- ✅ **允许商业使用**：内部部署、为客户交付自托管实例、嵌入商业产品均可以；
- ❌ **禁止作为 SaaS / 托管服务对外发布**：不得把本软件整体或其核心能力包装成
  多租户在线知识库服务对外提供或转售；
- 完整条款见 [`LICENSE`](LICENSE)。

第三方依赖各自适用其原有开源许可证。
