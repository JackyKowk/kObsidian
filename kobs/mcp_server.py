"""MCP 服务（HTTP JSON-RPC 2.0），挂载在 ``/mcp-server-obsidian``。

给 AI Agent 使用：可列出并**切换 Vault**，按库读写笔记，所有调用都受该 API Key
所属用户的目录 ACL 与"暂停服务"状态约束。

传输：Streamable HTTP（POST 单条或批量 JSON-RPC，返回 application/json）。
鉴权：``Authorization: Bearer <kobs_xxx>``（也接受管理后台会话令牌）。
会话：``initialize`` 返回 ``Mcp-Session-Id``，会话内记住当前 Vault。
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

from .security import PathEscapeError, norm_vpath
from .service import Principal, Service, ServiceError

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "kobsidian-manager"
SERVER_VERSION = "1.0.0"

INSTRUCTIONS = (
    "kObsidian：企业知识库（Obsidian Vault）管理服务。"
    "先调用 list_vaults 查看可访问的库，switch_vault 选择默认库，"
    "再使用 list_dir / read_note / write_note / search 等工具。"
    "所有路径都是虚拟路径（以 / 开头的库内相对路径），不要使用本机绝对路径。"
    "没有写权限的目录会返回 forbidden。"
)


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": props,
        "required": required or [],
        "additionalProperties": False,
    }


VAULT_ARG = {"type": "string", "description": "目标库 ID；省略时使用当前会话选中的库"}

TOOLS: list[dict] = [
    {
        "name": "list_vaults",
        "description": "列出当前凭据可访问的 Vault，并返回当前选中的库。",
        "inputSchema": _schema({}),
    },
    {
        "name": "switch_vault",
        "description": "切换会话当前 Vault；后续未显式指定 vault 的调用都作用于该库。",
        "inputSchema": _schema({"vault": {"type": "string", "description": "库 ID"}}, ["vault"]),
    },
    {
        "name": "vault_overview",
        "description": "查看库的概况：笔记数量、索引时间、同步状态、维护问题统计。",
        "inputSchema": _schema({"vault": VAULT_ARG}),
    },
    {
        "name": "list_dir",
        "description": "列出目录下的子目录与笔记（只返回有权读取的条目）。",
        "inputSchema": _schema({"path": {"type": "string", "default": "/"}, "vault": VAULT_ARG}),
    },
    {
        "name": "search",
        "description": "在可访问范围内全文检索笔记，返回路径、标题与命中片段。",
        "inputSchema": _schema(
            {"query": {"type": "string"}, "limit": {"type": "integer", "default": 10}, "vault": VAULT_ARG},
            ["query"],
        ),
    },
    {
        "name": "read_note",
        "description": "读取一篇笔记的全文、frontmatter 标签与摘要。",
        "inputSchema": _schema({"path": {"type": "string"}, "vault": VAULT_ARG}, ["path"]),
    },
    {
        "name": "write_note",
        "description": "写入笔记（需写权限）。mode: overwrite 覆盖 / append 追加 / create_only 仅新建。",
        "inputSchema": _schema(
            {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["overwrite", "append", "create_only"], "default": "overwrite"},
                "vault": VAULT_ARG,
            },
            ["path", "content"],
        ),
    },
    {
        "name": "create_note",
        "description": "新建笔记，已存在则报错（等价于 write_note 的 create_only）。",
        "inputSchema": _schema(
            {"path": {"type": "string"}, "content": {"type": "string", "default": ""}, "vault": VAULT_ARG},
            ["path"],
        ),
    },
    {
        "name": "delete_note",
        "description": "删除一篇笔记（需写权限）。",
        "inputSchema": _schema({"path": {"type": "string"}, "vault": VAULT_ARG}, ["path"]),
    },
    {
        "name": "move_note",
        "description": "移动或重命名笔记（需对源与目标目录都有写权限）。",
        "inputSchema": _schema(
            {"from_path": {"type": "string"}, "to_path": {"type": "string"}, "vault": VAULT_ARG},
            ["from_path", "to_path"],
        ),
    },
    {
        "name": "note_meta",
        "description": "读取笔记的元数据：标题、标签、摘要、更新时间、大小。",
        "inputSchema": _schema({"path": {"type": "string"}, "vault": VAULT_ARG}, ["path"]),
    },
    {
        "name": "maintenance_issues",
        "description": "查看库内未解决的维护问题（坏链、孤儿笔记、重复标题等）。",
        "inputSchema": _schema({"limit": {"type": "integer", "default": 20}, "vault": VAULT_ARG}),
    },
]


class MCPSessionStore:
    """内存会话（单进程）。多副本部署时可换 Redis。"""

    def __init__(self, ttl_seconds: int = 8 * 3600):
        self._sessions: dict[str, dict] = {}
        self.ttl = ttl_seconds

    def create(self, user_id: int, vault_id: str) -> str:
        sid = secrets.token_urlsafe(24)
        self._sessions[sid] = {"user_id": user_id, "vault": vault_id, "at": time.time()}
        self._gc()
        return sid

    def get(self, sid: str, user_id: int) -> dict | None:
        s = self._sessions.get(sid)
        if not s or s["user_id"] != user_id:
            return None
        if time.time() - s["at"] > self.ttl:
            self._sessions.pop(sid, None)
            return None
        s["at"] = time.time()
        return s

    def set_vault(self, sid: str, user_id: int, vault_id: str) -> bool:
        s = self.get(sid, user_id)
        if not s:
            return False
        s["vault"] = vault_id
        return True

    def drop_user(self, user_id: int) -> int:
        gone = [k for k, v in self._sessions.items() if v["user_id"] == user_id]
        for k in gone:
            self._sessions.pop(k, None)
        return len(gone)

    def _gc(self) -> None:
        now = time.time()
        for k in [k for k, v in self._sessions.items() if now - v["at"] > self.ttl]:
            self._sessions.pop(k, None)


class MCPServer:
    def __init__(self, service: Service, sessions: MCPSessionStore):
        self.svc = service
        self.sessions = sessions

    # ------------------------------------------------------------------ #
    def handle_http(
        self, body: bytes | str, principal: Principal, session_id: str = ""
    ) -> tuple[int, dict[str, str], bytes]:
        """返回 (status, headers, body)。"""
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return 400, {"Content-Type": "application/json"}, _err(None, -32700, "Parse error")

        if isinstance(payload, list):
            if not payload:
                return 400, {}, _err(None, -32600, "Invalid Request")
            responses = []
            new_sid = ""
            for item in payload:
                resp, sid = self._one(item, principal, session_id or new_sid)
                new_sid = new_sid or sid
                if resp is not None:
                    responses.append(resp)
            headers = {"Content-Type": "application/json"}
            if new_sid:
                headers["Mcp-Session-Id"] = new_sid
            return 200, headers, json.dumps(responses, ensure_ascii=False).encode()

        resp, sid = self._one(payload, principal, session_id)
        headers = {"Content-Type": "application/json"}
        if sid:
            headers["Mcp-Session-Id"] = sid
        if resp is None:
            return 202, headers, b""
        return 200, headers, json.dumps(resp, ensure_ascii=False).encode()

    # ------------------------------------------------------------------ #
    def _one(self, req: Any, principal: Principal, session_id: str) -> tuple[dict | None, str]:
        if not isinstance(req, dict):
            return _err(None, -32600, "Invalid Request"), ""
        rid = req.get("id")
        method = req.get("method") or ""
        params = req.get("params") or {}
        is_notification = "id" not in req

        try:
            if method == "initialize":
                vault = principal.root_vault or self.svc.s.default_vault_id()
                sid = self.sessions.create(principal.user_id or 0, vault)
                result = {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": INSTRUCTIONS,
                }
                return (None if is_notification else _ok(rid, result)), sid

            if method in ("notifications/initialized", "notifications/cancelled"):
                return None, ""

            if method == "ping":
                return _ok(rid, {}), ""

            if method == "tools/list":
                return _ok(rid, {"tools": TOOLS}), ""

            if method == "tools/call":
                name = params.get("name") or ""
                args = params.get("arguments") or {}
                session = self.sessions.get(session_id, principal.user_id or 0) if session_id else None
                vault_id = args.get("vault") or (session or {}).get("vault") or principal.root_vault
                content, is_error = self.call_tool(name, args, principal, session_id, vault_id)
                return _ok(rid, {"content": content, "isError": is_error}), ""

            if method == "resources/list":
                return _ok(rid, {"resources": []}), ""

            if method == "prompts/list":
                return _ok(rid, {"prompts": []}), ""

            return _err(rid, -32601, f"Method not found: {method}"), ""
        except ServiceError as exc:
            return _err(rid, -32000, f"{exc.message}", {"code": exc.code}), ""
        except PathEscapeError as exc:
            return _err(rid, -32000, f"路径非法: {exc}"), ""
        except Exception as exc:  # pragma: no cover
            return _err(rid, -32603, f"Internal error: {exc}"), ""

    # ------------------------------------------------------------------ #
    def call_tool(
        self,
        name: str,
        args: dict,
        principal: Principal,
        session_id: str,
        vault_id: str,
    ) -> tuple[list[dict], bool]:
        def text(obj: Any) -> list[dict]:
            body = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=2)
            return [{"type": "text", "text": body}]

        try:
            if name == "list_vaults":
                vis = self.svc.visible_vaults(principal)
                session = self.sessions.get(session_id, principal.user_id or 0) if session_id else None
                current = (session or {}).get("vault") or principal.root_vault
                data = [
                    {"id": v.id, "name": v.name, "description": v.description, "selected": v.id == current}
                    for v in self.svc.s.vaults()
                    if v.id in vis
                ]
                return text({"vaults": data, "current": current}), False

            if name == "switch_vault":
                target = str(args.get("vault") or "").strip()
                if target not in self.svc.visible_vaults(principal):
                    return text({"error": "无权访问该 Vault 或不存在", "vault": target}), True
                if session_id:
                    ok = self.sessions.set_vault(session_id, principal.user_id or 0, target)
                    if not ok:
                        sid = self.sessions.create(principal.user_id or 0, target)
                        return text({"ok": True, "vault": target, "session": sid}), False
                return text({"ok": True, "vault": target}), False

            if not vault_id:
                return text({"error": "未指定 Vault，请先 switch_vault"}), True

            if name == "vault_overview":
                ov = self.svc.overview(principal)
                vs = [v for v in ov["vaults"] if v["id"] == vault_id]
                return text(vs[0] if vs else {"error": "Vault 不可见"}), not bool(vs)

            if name == "list_dir":
                path = norm_vpath(args.get("path") or "/")
                return text(self.svc.list_dir(principal, vault_id, path)), False

            if name == "search":
                q = str(args.get("query") or "")
                limit = int(args.get("limit") or 10)
                return text({"results": self.svc.search(principal, q, vault_id=vault_id, limit=limit)}), False

            if name == "read_note":
                path = norm_vpath(args.get("path") or "")
                return text(self.svc.read_note(principal, vault_id, path)), False

            if name == "note_meta":
                path = norm_vpath(args.get("path") or "")
                note = self.svc.read_note(principal, vault_id, path)
                meta = {k: note[k] for k in ("path", "title", "tags", "summary", "size", "mtime", "can_write")}
                return text(meta), False

            if name in ("write_note", "create_note"):
                path = norm_vpath(args.get("path") or "")
                content = args.get("content")
                if content is None:
                    content = ""
                mode = args.get("mode") or ("create_only" if name == "create_note" else "overwrite")
                res = self.svc.write_note(principal, vault_id, path, str(content), mode=mode)
                return text(res), False

            if name == "delete_note":
                path = norm_vpath(args.get("path") or "")
                return text(self.svc.delete_note(principal, vault_id, path)), False

            if name == "move_note":
                src = norm_vpath(args.get("from_path") or "")
                dst = norm_vpath(args.get("to_path") or "")
                return text(self.svc.move_note(principal, vault_id, src, dst)), False

            if name == "maintenance_issues":
                from .maintenance import Maintenance

                m = Maintenance(self.svc.s, self.svc.db)
                limit = int(args.get("limit") or 20)
                return text({"issues": m.issues(vault_id, limit=limit), "summary": m.summary(vault_id)}), False

            return text({"error": f"未知工具: {name}"}), True
        except ServiceError as exc:
            return text({"error": exc.message, "code": exc.code}), True


# --------------------------------------------------------------------------- #
def _ok(rid: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _err(rid: Any, code: int, message: str, data: Any = None) -> dict:
    e = {"code": code, "message": message}
    if data is not None:
        e["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": e}


def tool_names() -> list[str]:
    return [t["name"] for t in TOOLS]
