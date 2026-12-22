"""端到端示例：用 32 位 API Key 远程读写 main 知识库。

运行::

    set KOBS_API_KEY=<你的32位密钥>        # PowerShell: $env:KOBS_API_KEY="kobs_..."
    set KOBS_BASE_URL=http://127.0.0.1:8989
    python examples/demo_usage.py

脚本会在 /技术知识 下建一篇样例笔记、读回、追加、检索、查巡检，最后删除，不动你的真实内容。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from kobs_client import KobsClient, KobsError  # noqa: E402

BASE = os.environ.get("KOBS_BASE_URL", "http://127.0.0.1:8989")
KEY = os.environ.get("KOBS_API_KEY", "")
NOTE = "/技术知识/SDK样例.md"

if not KEY:
    sys.exit("请先设置环境变量 KOBS_API_KEY（32 位，kobs_ 开头）")

kb = KobsClient(BASE, KEY)

print("1) 我是谁：", kb.me()["principal"], "默认库：", kb.me()["root"]["vault_id"])

print("2) 列根目录：", [e["path"] for e in kb.list_dir("/")["entries"]])

print("3) 写笔记：", kb.write(NOTE, "---\ntags: [SDK, 示例]\n---\n\n# SDK 写入\n\n来自 kobs_client.py\n"))

print("4) 读回：", kb.read(NOTE)["title"], "| 标签", kb.read(NOTE)["tags"])

kb.append(NOTE, "\n追加一行。\n")
print("5) 追加后大小：", kb.read(NOTE)["size"])

print("6) 全文检索「SDK」：", [h["path"] for h in kb.search("SDK")["results"]])

print("7) 巡检未解决：", kb.issues()["summary"]["total"], "条")

print("8) 调度式工具调用 vault_overview：", kb.invoke("vault_overview", {})["ok"])

print("9) 删除：", kb.delete(NOTE))

# 越界路径会被服务端拒绝，SDK 抛 KobsError，可直接按 code 分支处理
try:
    kb.write("/技术知识/../../etc/passwd", "x")
except KobsError as exc:
    print("10) 越界被拒：", exc.status, exc.code, "|", exc.message)
