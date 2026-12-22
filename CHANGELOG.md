# 更新日志

本项目记录各版本的重要变更。格式参考 [Keep a Changelog](https://keepachangelog.com/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.0.0] - 2026-12-22

首个公开发布版本。

### 新增

- 多 Vault 管理：索引、校验、Git 同步，界面只暴露虚拟路径。
- 用户与目录前缀级 ACL（读/写分离）、用户暂停/恢复。
- 后台守护：增量索引、Git 提交/拉取/推送、维护巡检、AI 元数据队列。
- 维护巡检：坏链、孤儿笔记、空笔记、重复标题、frontmatter 问题、无标签、陈旧笔记。
- AI 元数据：离线启发式摘要/标签，可切换任意 OpenAI 兼容端点。
- CLI：初始化、索引、同步、巡检、用户、密钥、守护等命令。
- MCP 服务（Streamable HTTP，JSON-RPC 2.0），12 个工具，支持会话内切换 Vault。
- 上层调度对接：能力清单 manifest、统一调用 invoke、HMAC 签名 Webhook 事件。
- 五节点编排流水线：检索 → 分析 → 执行 → 审核 → 人工，风险分级、审核评分、驳回回滚。
- Web 管理界面（原生 JS，深色主题，无构建步骤）。
- 单元测试与端到端联调脚本。
- 零依赖 Python 客户端与可运行示例。

### 许可

- 采用 kObsidian Non-SaaS Commercial License：允许商业使用，禁止作为 SaaS/托管服务对外发布。
