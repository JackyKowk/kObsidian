"""面向上层 AI 调度的集成面：能力清单、统一调用、事件推送。

上层编排器（Orchestrator）只需三件事：

1. ``GET  /api/v1/agent/manifest``        发现本服务的身份、能力与工具 schema
2. ``POST /api/v1/agent/invoke``          用 ``{tool, arguments}`` 统一调用（与 MCP 同一套工具）
3. ``POST <webhook_url>``                 接收本服务推送的事件（笔记变更、同步、维护告警）

事件使用 HMAC-SHA256 签名：``X-KObs-Signature: sha256=<hex>``，
签名原文为 ``<timestamp>.<raw_body>``，头部 ``X-KObs-Timestamp``。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import threading
import time
from typing import Any

import httpx

from . import __version__
from .mcp_server import TOOLS, MCPServer
from .service import Principal, Service, ServiceError
from .settings import Settings

EVENT_KINDS = [
    "note.created",
    "note.updated",
    "note.deleted",
    "note.moved",
    "vault.indexed",
    "vault.synced",
    "maintenance.alert",
    "user.suspended",
]


class EventBus:
    """轻量事件总线：内存环形缓冲 + 异步 webhook 投递。"""

    def __init__(self, settings: Settings, service: Service):
        self.s = settings
        self.svc = service
        self._q: queue.Queue[dict] = queue.Queue(maxsize=1000)
        self._recent: list[dict] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(target=self._run, name="kobs-events", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()

    # ---------------- 发布 ----------------
    def emit(self, kind: str, payload: dict, *, actor: str = "system", vault_id: str = "") -> dict:
        evt = {
            "id": f"{int(time.time() * 1000)}-{os.urandom(3).hex()}",
            "kind": kind,
            "at": time.time(),
            "actor": actor,
            "vault_id": vault_id,
            "payload": payload,
            "service": "kobsidian-manager",
            "version": __version__,
        }
        with self._lock:
            self._recent.append(evt)
            del self._recent[:-200]
        try:
            self._q.put_nowait(evt)
        except queue.Full:
            pass
        return evt

    def recent(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(reversed(self._recent[-limit:]))

    # ---------------- 投递 ----------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                evt = self._q.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._deliver(evt)
            except Exception:
                pass

    def _deliver(self, evt: dict) -> None:
        cfg = self.s.orchestrator_cfg
        url = (cfg.get("webhook_url") or "").strip()
        if not url:
            return
        body = json.dumps(evt, ensure_ascii=False, separators=(",", ":")).encode()
        ts = str(int(time.time()))
        secret = os.environ.get(cfg.get("webhook_secret_env", "KOBS_WEBHOOK_SECRET"), "")
        headers = {
            "Content-Type": "application/json",
            "X-KObs-Event": evt["kind"],
            "X-KObs-Timestamp": ts,
        }
        if secret:
            sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
            headers["X-KObs-Signature"] = f"sha256={sig}"
        try:
            with httpx.Client(timeout=8) as client:
                client.post(url, content=body, headers=headers)
        except Exception:
            return


class AgentFacade:
    """上层 AI 调度的统一入口。"""

    def __init__(self, service: Service, mcp: MCPServer, events: EventBus):
        self.svc = service
        self.mcp = mcp
        self.events = events

    # ------------------------------------------------------------------ #
    def manifest(self, principal: Principal) -> dict:
        s = self.svc.s
        base = s.server.get("base_url", "").rstrip("/")
        return {
            "service": {
                "name": "kobsidian-manager",
                "display_name": "kObsidian 知识库管理服务",
                "version": __version__,
                "kind": "knowledge-base",
                "description": "多 Vault 知识库管理：读写、索引、全文检索、Git 同步、维护巡检、AI 元数据加工。",
                "manifest_version": s.orchestrator_cfg.get("manifest_version", "1.0"),
                "protocols": ["http-json", "mcp-http"],
            },
            "endpoints": {
                "manifest": f"{base}/api/v1/agent/manifest",
                "invoke": f"{base}/api/v1/agent/invoke",
                "mcp": f"{base}/mcp-server-obsidian",
                "health": f"{base}/api/v1/health",
                "openapi": f"{base}/openapi.json",
            },
            "auth": {
                "scheme": "bearer",
                "header": "Authorization: Bearer <api_key>",
                "key_prefix": s.auth_cfg.get("api_key_prefix", "kobs_"),
                "notes": "每个 Key 绑定一个用户，其目录读/写权限与暂停状态实时生效。",
            },
            "tenancy": {
                "default_root_vault": s.default_vault_id(),
                "vaults": [
                    {"id": v.id, "name": v.name, "alias": v.alias}
                    for v in s.vaults()
                    if v.id in self.svc.visible_vaults(principal)
                ],
                "path_semantics": "virtual-path",
                "path_example": "/技术知识/xxx.md",
            },
            "capabilities": {
                "read": True,
                "write": principal.role in ("admin", "editor", "agent"),
                "search": True,
                "git_sync": bool(s.git_cfg.get("enabled")),
                "maintenance": bool(s.maintenance_cfg.get("enabled")),
                "ai_enrichment": bool(s.ai_cfg.get("enabled")),
                "multi_vault": len(s.vaults()) > 1,
            },
            "tools": TOOLS,
            "events": {
                "kinds": EVENT_KINDS,
                "delivery": "webhook",
                "signature": "HMAC-SHA256 over '<timestamp>.<body>' in X-KObs-Signature",
                "replay_endpoint": f"{base}/api/v1/agent/events",
            },
            "limits": {
                "max_content_bytes": 8 * 1024 * 1024,
                "max_search_results": 100,
                "rate_limit": "none（内网部署，可按需在网关限流）",
            },
            "generated_at": time.time(),
        }

    # ------------------------------------------------------------------ #
    def invoke(self, principal: Principal, tool: str, arguments: dict | None = None, *, vault: str = "") -> dict:
        if not tool:
            raise ServiceError("缺少 tool 名称", 400, "bad_request")
        known = {t["name"] for t in TOOLS}
        if tool not in known:
            raise ServiceError(f"未知工具 {tool}；可用：{sorted(known)}", 400, "unknown_tool")
        args = dict(arguments or {})
        vault_id = vault or args.pop("vault", "") or principal.root_vault
        content, is_error = self.mcp.call_tool(tool, args, principal, session_id="", vault_id=vault_id)
        text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
        data: Any = text
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            pass
        return {"ok": not is_error, "tool": tool, "vault": vault_id, "data": data}
