"""FastAPI 应用：管理后台 API + 静态界面 + MCP 端点 + 调度对接端点。"""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .db import Database
from .agent_api import AgentFacade, EventBus
from .ai_enrich import AIEnricher
from .git_sync import GitSync
from .maintenance import Maintenance
from .mcp_server import MCPServer, MCPSessionStore
from .pipeline import Pipeline
from .scheduler import Scheduler
from .security import PathEscapeError, norm_vpath, verify_session
from .service import Principal, Service, ServiceError
from .settings import Settings, get_settings
from .task import TaskGateway
from .vaults import VaultIndex

log = logging.getLogger("kobs.api")

COOKIE_NAME = "kobs_session"
SHARED: dict[str, Any] = {}


# --------------------------------------------------------------------------- #
# 请求模型
# --------------------------------------------------------------------------- #
class LoginBody(BaseModel):
    username: str
    password: str


class PasswordBody(BaseModel):
    old_password: str = ""
    new_password: str


class UserCreateBody(BaseModel):
    username: str
    password: str
    role: str = "editor"
    display_name: str = ""
    root_vault: str = ""
    note: str = ""
    rules: list["RuleBody"] | None = None
    issue_key: bool = True


class UserUpdateBody(BaseModel):
    display_name: str | None = None
    role: str | None = None
    root_vault: str | None = None
    note: str | None = None
    status: str | None = None


class RuleBody(BaseModel):
    vault_id: str
    path_prefix: str = "/"
    can_read: bool = True
    can_write: bool = False


class SuspendBody(BaseModel):
    suspended: bool = True


class TokenBody(BaseModel):
    name: str = "default"


class WriteBody(BaseModel):
    path: str
    content: str = ""
    mode: str = "overwrite"


class MoveBody(BaseModel):
    from_path: str
    to_path: str


class MkdirBody(BaseModel):
    path: str


class PipelineBody(BaseModel):
    kind: str = "write"          # write | create | move | delete | reorganize
    vault_id: str = ""
    path: str = ""
    target_path: str = ""
    content: str = ""
    mode: str = "overwrite"
    note: str = ""


class TaskBody(BaseModel):
    """统一入口：一句话说清要干什么。"""

    instruction: str = ""
    vault_id: str = ""
    path: str = ""               # 可选：显式给路径，避免从自然语言里猜
    target_path: str = ""        # 移动类用
    content: str = ""            # 写入类推荐显式给正文
    mode: str = "overwrite"


class TaskDecideBody(BaseModel):
    decision: str                # approve | reject
    note: str = ""


class DecideBody(BaseModel):
    decision: str                # approve | reject
    note: str = ""


class InvokeBody(BaseModel):
    tool: str
    arguments: dict = Field(default_factory=dict)
    vault: str = ""


class EnqueueBody(BaseModel):
    paths: list[str] = Field(default_factory=list)
    missing: bool = True


# 前向引用（UserCreateBody.rules 引用了后面定义的 RuleBody）
UserCreateBody.model_rebuild()


# --------------------------------------------------------------------------- #
# 依赖
# --------------------------------------------------------------------------- #
def svc() -> Service:
    return SHARED["service"]


def st() -> Settings:
    return SHARED["settings"]


def _token_from_request(request: Request) -> tuple[str, str]:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        prefix = SHARED["settings"].auth_cfg.get("api_key_prefix", "kobs_")
        return ("api_key" if tok.startswith(prefix) else "session", tok)
    cookie = request.cookies.get(COOKIE_NAME, "")
    if cookie:
        return ("session", cookie)
    return ("", "")


def principal_of(request: Request) -> Principal:
    kind, token = _token_from_request(request)
    if not token:
        raise HTTPException(status_code=401, detail="未登录或缺少访问令牌")
    try:
        if kind == "api_key":
            return svc().principal_from_api_key(token)
        payload = verify_session(token, st().secret)
        if payload:
            return svc().principal_from_session(token)
        # 会话令牌无效时再尝试按 API Key 处理（便于脚本直接带 Key）
        try:
            return svc().principal_from_api_key(token)
        except ServiceError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message)


def admin_only(p: Principal = Depends(principal_of)) -> Principal:
    if not p.is_admin:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return p


def _pipe() -> Pipeline:
    pipe = SHARED.get("pipeline")
    if pipe is None:
        raise HTTPException(503, "编排引擎尚未初始化")
    return pipe


def _tasks() -> TaskGateway:
    gw = SHARED.get("tasks")
    if gw is None:
        raise HTTPException(503, "任务网关尚未初始化")
    return gw


def _nodes_meta() -> list[dict]:
    return [
        {"key": "retrieve", "label": "检索子 Agent", "icon": "🔍",
         "desc": "全文检索 + 同目录邻居 + 正文引用，产出证据集"},
        {"key": "analyze", "label": "分析子 Agent", "icon": "📊",
         "desc": "判断新建/更新/删除/编排，评估风险与冲突"},
        {"key": "execute", "label": "执行子 Agent", "icon": "🚀",
         "desc": "生成 diff 并按策略落盘，原内容留作回滚"},
        {"key": "review", "label": "审核子 Agent", "icon": "🛡️",
         "desc": "校验命名/元数据/链接/体积/变更幅度，给出评分"},
        {"key": "human", "label": "人工处理", "icon": "🙋",
         "desc": "高风险或审核未过时兜底，批准才真正生效"},
    ]


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else ""


def _err(exc: ServiceError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"error": exc.message, "code": exc.code})


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = SHARED.get("settings") or get_settings()
    db = Database(settings.db_path)
    service = Service(settings, db)
    service.bootstrap()
    events = EventBus(settings, service)
    mcp = MCPServer(service, MCPSessionStore())
    agent = AgentFacade(service, mcp, events)
    scheduler = Scheduler(settings, db, service, events)
    scheduler.register_defaults()
    # 五节点编排：写入 / 移动 / 删除 / 重新编排的统一入口
    pipe = Pipeline(service, emitter=events.emit)
    service.pipeline = pipe
    tasks = TaskGateway(service)
    SHARED.update(
        {
            "settings": settings,
            "db": db,
            "service": service,
            "events": events,
            "mcp": mcp,
            "agent": agent,
            "scheduler": scheduler,
            "pipeline": pipe,
            "tasks": tasks,
        }
    )
    events.start()
    scheduler.start()
    # 首次启动自动建立索引（数据量大时改为手动）
    if os.environ.get("KOBS_INDEX_ON_START", "1") != "0":
        idx = VaultIndex(settings, db)
        for v in settings.vaults():
            if v.enabled:
                try:
                    idx.reindex(v)
                except Exception:
                    log.exception("启动索引失败 %s", v.id)
    log.info("kObsidian %s 已启动", __version__)
    try:
        yield
    finally:
        scheduler.stop()
        events.stop()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    SHARED["settings"] = settings
    app = FastAPI(
        title="kObsidian",
        version=__version__,
        description="企业知识库（多 Vault Obsidian）管理后台：用户与目录权限、索引检索、Git 同步、自动维护、AI 元数据、MCP 服务。",
        lifespan=lifespan,
    )
    origins = settings.server.get("allow_origin") or []
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    # ---------------- 统一错误体 ----------------
    # 所有失败一律返回 {"error": "...", "code": "..."}，方便第三方工具按 code 判断。
    _CODE_BY_STATUS = {
        400: "bad_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        409: "conflict",
        413: "payload_too_large",
        422: "invalid_request",
        429: "rate_limited",
        500: "server_error",
    }

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(request: Request, exc: StarletteHTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": str(exc.detail), "code": _CODE_BY_STATUS.get(exc.status_code, "error")},
            headers=getattr(exc, "headers", None) or None,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(request: Request, exc: RequestValidationError):
        detail = ""
        errs = exc.errors()
        if errs:
            loc = ".".join(str(x) for x in errs[0].get("loc", ()) if x != "body")
            detail = f"{loc} {errs[0].get('msg', '')}".strip()
        return JSONResponse(
            status_code=422,
            content={"error": f"参数不合法：{detail}" if detail else "参数不合法", "code": "invalid_request"},
        )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if request.url.path.startswith("/mcp"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    # ---------------- 健康检查 / 入口 ---------------- #
    @app.get("/api/v1/health")
    def health():
        s = SHARED["settings"]
        return {
            "status": "ok",
            "service": "kobsidian-manager",
            "version": __version__,
            "time": time.time(),
            "vaults": len([v for v in s.vaults() if v.enabled]),
            "scheduler": SHARED["scheduler"].status()["running"],
            "git_backend": "dulwich" if SHARED["scheduler"].git.available() else "unavailable",
        }

    @app.get("/api/v1/meta")
    def meta():
        s = SHARED["settings"]
        return {
            "version": __version__,
            "vaults": [{"id": v.id, "name": v.name} for v in s.vaults()],
            "roles": ["admin", "editor", "viewer", "agent"],
            "default_vault": s.default_vault_id(),
            "auth": {"cookie": COOKIE_NAME, "bearer": True, "api_key_prefix": s.auth_cfg.get("api_key_prefix")},
        }

    # ---------------- 认证 ---------------- #
    @app.post("/api/v1/auth/login")
    def login(body: LoginBody, request: Request, response: Response):
        try:
            data = svc().login(body.username, body.password, ip=_client_ip(request))
        except ServiceError as exc:
            return _err(exc)
        response.set_cookie(
            COOKIE_NAME,
            data["token"],
            httponly=True,
            samesite="lax",
            max_age=data["expires_in"],
            path="/",
        )
        data.pop("token", None)
        return data

    @app.post("/api/v1/auth/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/v1/auth/me")
    def me(p: Principal = Depends(principal_of)):
        user = svc().get_user(p.user_id) if p.user_id else None
        return {"user": user, "principal": {"username": p.username, "role": p.role, "kind": p.kind}, "root": svc().vault_root_display(p)}

    @app.post("/api/v1/auth/password")
    def change_password(body: PasswordBody, p: Principal = Depends(principal_of)):
        if not p.user_id:
            raise HTTPException(400, "该凭据不支持改密")
        s = svc()
        row = s.get_user_by_name(p.username)
        from .security import verify_password

        if not verify_password(body.old_password, row["password_hash"]):
            raise HTTPException(400, "原口令不正确")
        try:
            s.set_password(p.user_id, body.new_password, must_change=False)
        except ServiceError as exc:
            return _err(exc)
        s.audit(p, "auth.password_change")
        return {"ok": True}

    # ---------------- 概览 ---------------- #
    @app.get("/api/v1/overview")
    def overview(p: Principal = Depends(principal_of)):
        data = svc().overview(p)
        if p.is_admin:
            data["scheduler"] = SHARED["scheduler"].status()
            data["maintenance"] = Maintenance(st(), SHARED["db"]).summary()
            db = SHARED["db"]
            row = db.query_one("SELECT COUNT(*) AS n FROM audit WHERE ts > ?", (time.time() - 86400,))
            data["audit_24h"] = row["n"] if row else 0
            data["ai_pending"] = AIEnricher(st(), db).pending_count()
        return data

    # ---------------- 用户 ---------------- #
    @app.get("/api/v1/users")
    def list_users(_: Principal = Depends(admin_only)):
        return {"users": svc().list_users()}

    @app.post("/api/v1/users")
    def create_user(body: UserCreateBody, p: Principal = Depends(admin_only)):
        try:
            u = svc().create_user(
                username=body.username,
                password=body.password,
                role=body.role,
                display_name=body.display_name,
                root_vault=body.root_vault,
                note=body.note,
                actor=p.username,
                default_rules=[r.model_dump() for r in body.rules] if body.rules else None,
                issue_key=body.issue_key,
            )
        except ServiceError as exc:
            return _err(exc)
        return {"user": u, "api_key": u.pop("api_key", None)}

    @app.get("/api/v1/users/{user_id}")
    def get_user(user_id: int, _: Principal = Depends(admin_only)):
        try:
            return {"user": svc().get_user(user_id)}
        except ServiceError as exc:
            return _err(exc)

    @app.patch("/api/v1/users/{user_id}")
    def update_user(user_id: int, body: UserUpdateBody, p: Principal = Depends(admin_only)):
        try:
            u = svc().update_user(user_id, **body.model_dump(exclude_none=True))
        except ServiceError as exc:
            return _err(exc)
        svc().audit(p, "user.update", detail=json.dumps(body.model_dump(exclude_none=True), ensure_ascii=False))
        return {"user": u}

    @app.delete("/api/v1/users/{user_id}")
    def delete_user(user_id: int, p: Principal = Depends(admin_only)):
        try:
            svc().delete_user(user_id)
        except ServiceError as exc:
            return _err(exc)
        return {"ok": True}

    @app.post("/api/v1/users/{user_id}/suspend")
    def suspend_user(user_id: int, body: SuspendBody, p: Principal = Depends(admin_only)):
        try:
            u = svc().suspend_user(user_id, body.suspended)
        except ServiceError as exc:
            return _err(exc)
        if body.suspended:
            SHARED["mcp"].sessions.drop_user(user_id)
            SHARED["events"].emit("user.suspended", {"user_id": user_id, "username": u["username"]}, actor=p.username)
        svc().audit(p, "user.suspend" if body.suspended else "user.resume", detail=u["username"])
        return {"user": u}

    @app.post("/api/v1/users/{user_id}/password")
    def reset_password(user_id: int, body: PasswordBody, p: Principal = Depends(admin_only)):
        try:
            svc().set_password(user_id, body.new_password, must_change=True)
        except ServiceError as exc:
            return _err(exc)
        svc().audit(p, "user.password_reset", detail=str(user_id))
        return {"ok": True}

    @app.get("/api/v1/users/{user_id}/rules")
    def list_rules(user_id: int, _: Principal = Depends(admin_only)):
        return {"rules": svc().list_rules(user_id)}

    @app.put("/api/v1/users/{user_id}/rules")
    def put_rule(user_id: int, body: RuleBody, p: Principal = Depends(admin_only)):
        try:
            rule = svc().upsert_rule(
                user_id,
                vault_id=body.vault_id,
                path_prefix=body.path_prefix,
                can_read=body.can_read,
                can_write=body.can_write,
            )
        except ServiceError as exc:
            return _err(exc)
        return {"rule": rule, "rules": svc().list_rules(user_id)}

    @app.delete("/api/v1/users/{user_id}/rules/{rule_id}")
    def del_rule(user_id: int, rule_id: int, p: Principal = Depends(admin_only)):
        svc().delete_rule(user_id, rule_id)
        return {"rules": svc().list_rules(user_id)}

    @app.get("/api/v1/users/{user_id}/tokens")
    def list_tokens(user_id: int, _: Principal = Depends(admin_only)):
        return {"tokens": svc().list_tokens(user_id)}

    @app.post("/api/v1/users/{user_id}/tokens")
    def issue_token(user_id: int, body: TokenBody, p: Principal = Depends(admin_only)):
        try:
            tok = svc().issue_api_token(user_id, body.name)
        except ServiceError as exc:
            return _err(exc)
        return tok

    @app.delete("/api/v1/tokens/{token_id}")
    def revoke_token(token_id: int, p: Principal = Depends(admin_only)):
        svc().revoke_token(token_id)
        return {"ok": True}

    @app.post("/api/v1/users/{user_id}/tokens/rotate")
    def rotate_token(user_id: int, body: TokenBody, p: Principal = Depends(admin_only)):
        """作废旧密钥并重新签发一把 32 位密钥（明文仅此一次返回）。"""
        try:
            tok = svc().rotate_api_token(user_id, body.name)
        except ServiceError as exc:
            return _err(exc)
        return tok

    # ---------------- Vault ---------------- #
    @app.get("/api/v1/vaults")
    def vaults(p: Principal = Depends(principal_of)):
        return svc().overview(p)["vaults"]

    @app.get("/api/v1/vaults/{vault_id}/tree")
    def vault_tree(vault_id: str, depth: int = 2, p: Principal = Depends(principal_of)):
        try:
            return svc().tree(p, vault_id, depth=max(1, min(depth, 5)))
        except ServiceError as exc:
            return _err(exc)

    @app.get("/api/v1/vaults/{vault_id}/dir")
    def list_dir(vault_id: str, path: str = "/", p: Principal = Depends(principal_of)):
        try:
            return svc().list_dir(p, vault_id, path)
        except ServiceError as exc:
            return _err(exc)

    @app.post("/api/v1/vaults/{vault_id}/reindex")
    def reindex(vault_id: str, full: bool = False, p: Principal = Depends(admin_only)):
        v = st().vault(vault_id)
        if not v:
            raise HTTPException(404, "Vault 不存在")
        res = SHARED["service"].index.reindex(v, full=full)
        SHARED["events"].emit("vault.indexed", res.as_dict(), actor=p.username, vault_id=vault_id)
        return res.as_dict()

    @app.get("/api/v1/vaults/{vault_id}/git")
    def git_info(vault_id: str, p: Principal = Depends(admin_only)):
        v = st().vault(vault_id)
        if not v:
            raise HTTPException(404, "Vault 不存在")
        git = SHARED["scheduler"].git
        return {"info": git.info(v), "log": git.log(v, limit=15), "status": git.status(v)}

    @app.post("/api/v1/vaults/{vault_id}/git/sync")
    def git_sync(vault_id: str, p: Principal = Depends(admin_only)):
        v = st().vault(vault_id)
        if not v:
            raise HTTPException(404, "Vault 不存在")
        git = SHARED["scheduler"].git
        rep = git.sync(v)
        SHARED["scheduler"]._record_sync(v, rep)
        SHARED["service"].audit(p, "git.sync", vault_id=vault_id, detail=rep.message)
        return {"report": rep.as_dict(), "info": git.info(v)}

    @app.get("/api/v1/vaults/{vault_id}/issues")
    def issues(vault_id: str, check: str = "", limit: int = 100, p: Principal = Depends(principal_of)):
        m = Maintenance(st(), SHARED["db"])
        return {"issues": m.issues(vault_id, check_name=check, limit=limit), "summary": m.summary(vault_id)}

    @app.post("/api/v1/vaults/{vault_id}/maintain")
    def maintain(vault_id: str, p: Principal = Depends(admin_only)):
        v = st().vault(vault_id)
        if not v:
            raise HTTPException(404, "Vault 不存在")
        res = Maintenance(st(), SHARED["db"]).run(v)
        SHARED["service"].audit(p, "vault.maintain", vault_id=vault_id, detail=json.dumps(res.counts, ensure_ascii=False))
        return res.as_dict()

    @app.get("/api/v1/maintenance")
    def maintenance_all(p: Principal = Depends(admin_only)):
        m = Maintenance(st(), SHARED["db"])
        return {"issues": m.issues(limit=200), "summary": m.summary()}

    @app.post("/api/v1/vaults/{vault_id}/ai/enqueue")
    def ai_enqueue(vault_id: str, body: EnqueueBody, p: Principal = Depends(admin_only)):
        v = st().vault(vault_id)
        if not v:
            raise HTTPException(404, "Vault 不存在")
        enr = AIEnricher(st(), SHARED["db"])
        n = 0
        if body.paths:
            n += enr.enqueue(v, body.paths)
        if body.missing:
            n += enr.enqueue_missing(v)
        return {"queued": n, "pending": enr.pending_count()}

    @app.post("/api/v1/vaults/{vault_id}/ai/run")
    def ai_run(vault_id: str, limit: int = 5, p: Principal = Depends(admin_only)):
        enr = AIEnricher(st(), SHARED["db"])
        results = enr.process_batch(limit=limit)
        return {"results": results, "pending": enr.pending_count()}

    @app.get("/api/v1/jobs")
    def jobs(status: str = "", limit: int = 100, _: Principal = Depends(admin_only)):
        sql = "SELECT * FROM jobs" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT ?"
        params = (status, limit) if status else (limit,)
        return {"jobs": [dict(r) for r in SHARED["db"].query(sql, params)]}

    # ---------------- 笔记 ---------------- #
    @app.get("/api/v1/vaults/{vault_id}/file")
    def read_file(vault_id: str, path: str, request: Request, p: Principal = Depends(principal_of)):
        try:
            return svc().read_note(p, vault_id, path, ip=_client_ip(request))
        except ServiceError as exc:
            return _err(exc)

    @app.put("/api/v1/vaults/{vault_id}/file")
    def write_file(vault_id: str, body: WriteBody, request: Request, p: Principal = Depends(principal_of)):
        try:
            res = svc().write_note(p, vault_id, body.path, body.content, mode=body.mode, ip=_client_ip(request))
        except ServiceError as exc:
            return _err(exc)
        SHARED["events"].emit(
            "note.created" if res.get("created") else "note.updated",
            {"vault_id": vault_id, "path": body.path, "action": body.mode},
            actor=p.username,
            vault_id=vault_id,
        )
        return res

    @app.delete("/api/v1/vaults/{vault_id}/file")
    def delete_file(vault_id: str, path: str, request: Request, p: Principal = Depends(principal_of)):
        try:
            res = svc().delete_note(p, vault_id, path, ip=_client_ip(request))
        except ServiceError as exc:
            return _err(exc)
        SHARED["events"].emit("note.deleted", {"vault_id": vault_id, "path": path}, actor=p.username, vault_id=vault_id)
        return res

    @app.post("/api/v1/vaults/{vault_id}/move")
    def move_file(vault_id: str, body: MoveBody, p: Principal = Depends(principal_of)):
        try:
            res = svc().move_note(p, vault_id, body.from_path, body.to_path)
        except ServiceError as exc:
            return _err(exc)
        SHARED["events"].emit(
            "note.moved",
            {"vault_id": vault_id, "from": body.from_path, "to": body.to_path},
            actor=p.username,
            vault_id=vault_id,
        )
        return res

    @app.post("/api/v1/vaults/{vault_id}/mkdir")
    def mkdir(vault_id: str, body: MkdirBody, p: Principal = Depends(principal_of)):
        try:
            return svc().mkdir(p, vault_id, body.path)
        except ServiceError as exc:
            return _err(exc)

    @app.get("/api/v1/search")
    def search(q: str = "", vault: str = "", limit: int = 20, p: Principal = Depends(principal_of)):
        try:
            return {"results": svc().search(p, q, vault_id=vault, limit=min(limit, 100))}
        except ServiceError as exc:
            return _err(exc)

    # ---------------- 审计 / 调度 ---------------- #
    @app.get("/api/v1/audit")
    def audit(limit: int = 100, action: str = "", _: Principal = Depends(admin_only)):
        sql = "SELECT * FROM audit" + (" WHERE action LIKE ?" if action else "") + " ORDER BY id DESC LIMIT ?"
        params = (f"%{action}%", limit) if action else (limit,)
        return {"audit": [dict(r) for r in SHARED["db"].query(sql, params)]}

    @app.get("/api/v1/scheduler")
    def scheduler_status(_: Principal = Depends(admin_only)):
        return SHARED["scheduler"].status()

    @app.post("/api/v1/scheduler/run/{task}")
    def scheduler_run(task: str, _: Principal = Depends(admin_only)):
        fn = getattr(SHARED["scheduler"], f"_fn_{task}", None)
        if not fn:
            raise HTTPException(404, "任务不存在")
        return {"task": task, "result": fn()}

    # ---------------- 上層 AI 调度对接 ---------------- #
    @app.get("/api/v1/agent/manifest")
    def agent_manifest(p: Principal = Depends(principal_of)):
        return SHARED["agent"].manifest(p)

    @app.post("/api/v1/agent/invoke")
    def agent_invoke(body: InvokeBody, p: Principal = Depends(principal_of)):
        try:
            return SHARED["agent"].invoke(p, body.tool, body.arguments, vault=body.vault)
        except ServiceError as exc:
            return _err(exc)

    @app.get("/api/v1/agent/events")
    def agent_events(limit: int = 50, _: Principal = Depends(admin_only)):
        return {"events": SHARED["events"].recent(limit)}

    # ================================================================== #
    # 统一任务入口：一句自然语言 → 意图 → 五节点编排（或直接读取）
    # 对外只需要这一个入口，节点细节全部在流水线内部
    # ================================================================== #
    @app.post("/api/v1/task")
    def task_submit(body: TaskBody, p: Principal = Depends(principal_of), request: Request = None):
        try:
            return _tasks().submit(
                p, body.instruction, vault_id=body.vault_id, path=body.path,
                target_path=body.target_path, content=body.content, mode=body.mode,
                ip=_client_ip(request) if request else "",
            )
        except ServiceError as exc:
            return _err(exc)

    @app.get("/api/v1/task/{task_id}")
    def task_get(task_id: int, p: Principal = Depends(principal_of)):
        try:
            return {"task": _tasks().get(p, task_id)}
        except ServiceError as exc:
            return _err(exc)

    @app.get("/api/v1/tasks")
    def task_list(status: str = "", limit: int = 20, p: Principal = Depends(principal_of)):
        rows = _tasks().list(p, status=status, limit=limit)
        return {"tasks": rows, "total": len(rows)}

    @app.post("/api/v1/task/{task_id}/decide")
    def task_decide(task_id: int, body: TaskDecideBody, p: Principal = Depends(admin_only)):
        """人工处理节点：批准（必要时落盘）或驳回（自动回滚）。"""
        try:
            task = _tasks().decide(p, task_id, body.decision, note=body.note)
        except ServiceError as exc:
            return _err(exc)
        SHARED["events"].emit(
            "pipeline.decided",
            {"request_id": task_id, "decision": body.decision, "status": task["status"]},
            actor=p.username, vault_id="",
        )
        return task

    # ================================================================== #
    # 管理控制台内部接口（仅 admin，界面使用；不在对外文档中暴露）
    # ================================================================== #
    @app.get("/api/v1/console/pipeline/stats")
    def console_pipeline_stats(p: Principal = Depends(admin_only)):
        return {"stats": _pipe().stats(), "nodes": _nodes_meta()}

    @app.get("/api/v1/console/pipeline/requests")
    def console_pipeline_list(status: str = "", kind: str = "", limit: int = 50,
                              p: Principal = Depends(admin_only)):
        rows = _pipe().list(status=status, kind=kind, limit=limit)
        return {"requests": rows, "total": len(rows)}

    @app.get("/api/v1/console/pipeline/requests/{request_id}")
    def console_pipeline_detail(request_id: int, p: Principal = Depends(admin_only)):
        try:
            return {"request": _pipe().get(request_id)}
        except ServiceError as exc:
            return _err(exc)

    @app.post("/api/v1/console/pipeline/requests/{request_id}/decide")
    def console_pipeline_decide(request_id: int, body: DecideBody, p: Principal = Depends(admin_only)):
        try:
            req = _pipe().decide(request_id, body.decision, note=body.note, actor=p.username)
        except ServiceError as exc:
            return _err(exc)
        SHARED["events"].emit(
            "pipeline.decided",
            {"request_id": request_id, "decision": body.decision, "status": req["status"]},
            actor=p.username, vault_id=req.get("vault_id", ""),
        )
        return {"request": req}

    @app.post("/api/v1/console/pipeline/requests/{request_id}/retry")
    def console_pipeline_retry(request_id: int, p: Principal = Depends(admin_only)):
        pipe = _pipe()
        req = pipe.get(request_id)
        if req["status"] not in ("failed", "rejected"):
            raise HTTPException(409, "只有失败或已驳回的请求可以重跑")
        pipe.db.execute("UPDATE pipeline_requests SET status='running', node='retrieve' WHERE id=?",
                        (request_id,))
        pipe.db.execute("DELETE FROM pipeline_steps WHERE request_id=?", (request_id,))
        return {"request": pipe.run(request_id)}

    @app.get("/api/v1/console/pipeline/events")
    def console_pipeline_events(limit: int = 30, p: Principal = Depends(admin_only)):
        return {"events": _pipe().events(limit)}

    @app.get("/api/v1/console/pipeline/nodes")
    def console_pipeline_nodes(p: Principal = Depends(admin_only)):
        return {"nodes": _nodes_meta()}

    # ---------------- MCP ---------------- #
    @app.post("/mcp-server-obsidian")
    async def mcp_post(request: Request):
        p = principal_of(request)
        body = await request.body()
        sid = request.headers.get("mcp-session-id", "")
        status, headers, payload = SHARED["mcp"].handle_http(body, p, sid)
        return Response(content=payload, status_code=status, headers=headers)

    @app.get("/mcp-server-obsidian")
    def mcp_get(request: Request):
        # 部分客户端会先发 GET 探测 SSE；这里返回能力提示，引导使用 Streamable HTTP
        accept = request.headers.get("accept", "")
        if "text/event-stream" in accept:
            def gen():
                yield "event: endpoint\ndata: /mcp-server-obsidian\n\n"

            return Response(content="".join(gen()), media_type="text/event-stream")
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "transport": "streamable-http",
                "hint": "请使用 POST /mcp-server-obsidian 发送 JSON-RPC 请求，Authorization: Bearer <api_key>",
                "server": {"name": "kobsidian-manager", "version": __version__},
            }
        )

    # ---------------- 静态界面 ---------------- #
    web_dir = settings.web_dir
    if web_dir.exists():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

    @app.get("/")
    def index():
        f = web_dir / "index.html"
        if not f.exists():
            return JSONResponse({"service": "kobsidian-manager", "version": __version__, "ui": "missing"})
        return FileResponse(str(f))

    @app.get("/favicon.ico")
    def favicon():
        f = web_dir / "favicon.svg"
        if f.exists():
            return FileResponse(str(f), media_type="image/svg+xml")
        return Response(status_code=204)

    return app


app = create_app()


def main() -> None:
    import uvicorn

    s = get_settings()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    uvicorn.run(
        "kobs.api:app",
        host=s.server.get("host", "127.0.0.1"),
        port=int(s.server.get("port", 8989)),
        log_level="info",
    )


if __name__ == "__main__":
    main()
