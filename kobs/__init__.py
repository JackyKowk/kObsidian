"""kObsidian —— 企业级 Obsidian 知识库管理后台.

模块划分::

    settings       配置与路径
    db             SQLite 存储层
    security       口令哈希 / 令牌 / 虚拟路径沙箱
    vaults         Vault 注册表与索引
    service        业务服务层（用户、权限、审计、笔记读写）
    git_sync       基于 dulwich 的 Git 同步（不依赖本机 git）
    maintenance    自动维护检查
    ai_enrich      AI 元数据加工（可插拔 provider）
    mcp_server     MCP 服务（/mcp-server-obsidian）
    agent_api      面向上层 AI 调度的统一调用面
    api            FastAPI 应用与后台管理界面
    scheduler      后台守护进程
    cli            命令行工具
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
