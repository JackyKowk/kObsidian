"""业务服务层：用户、权限（ACL）、笔记读写、审计。

权限模型
--------
* 每个用户有 ``root_vault``：管理界面里该用户的"根目录"默认映射到它（默认 main）。
* 授权粒度 = **目录级前缀**：``(vault_id, path_prefix, can_read, can_write)``。
  例如 ``(main, /技术知识, r=1, w=0)`` 表示只读该目录及其子目录。
* 匹配规则：取**最长前缀匹配**的规则，未命中即拒绝（默认拒绝）。
* 角色：``admin`` 全权；``editor/viewer/agent`` 一律受 ACL 约束。
* 用户状态 ``suspended`` 时，登录、API Key、MCP 会话立即失效（暂停服务）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .db import Database
from .security import (
    PathEscapeError,
    fs_to_vpath,
    hash_password,
    hash_token,
    is_under,
    join_vpath,
    new_api_token,
    norm_vpath,
    parent_vpath,
    password_strength_error,
    sign_session,
    verify_password,
    verify_session,
    vpath_to_fs,
)
from .settings import Settings, VaultConfig, is_safe_id
from .vaults import VaultIndex, make_summary, parse_note

ROLES = {"admin", "editor", "viewer", "agent"}
STATUSES = {"active", "suspended"}
NOTE_EXTS = {".md", ".markdown", ".txt", ".canvas"}
MAX_WRITE_BYTES = 8 * 1024 * 1024


class ServiceError(Exception):
    """业务异常，携带 HTTP 语义。"""

    def __init__(self, message: str, status: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


@dataclass
class Principal:
    """已认证主体。"""

    user_id: int | None
    username: str
    role: str
    root_vault: str = ""
    kind: str = "session"  # session | api_key | system
    display_name: str = ""

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class Service:
    def __init__(self, settings: Settings, db: Database | None = None):
        self.s = settings
        self.db = db or Database(settings.db_path)
        self.index = VaultIndex(settings, self.db)
        # 五节点编排引擎，由 api.py 装配（延迟导入避免循环依赖）
        self.pipeline = None

    # ------------------------------------------------------------------ #
    # 编排闸门
    # ------------------------------------------------------------------ #
    def pipeline_gate(self, principal: Principal, action: str):
        """需要走五节点流程时返回编排引擎实例，否则返回 None。"""
        pipe = self.pipeline
        if pipe is None or not pipe.enabled():
            return None
        return pipe if pipe.should_gate(principal, action) else None

    # ================================================================== #
    # 初始化
    # ================================================================== #
    def bootstrap(self) -> None:
        admin_cfg = self.s.raw["admin"]
        row = self.db.query_one("SELECT COUNT(*) AS n FROM users")
        if row and row["n"] == 0:
            pwd = admin_cfg.get("initial_password") or "kobs-admin"
            self.create_user(
                username=admin_cfg.get("username") or "admin",
                password=pwd,
                role="admin",
                display_name="系统管理员",
                root_vault=self.s.default_vault_id(),
                must_change_password=True,
                actor="system",
            )
            self.db.kv_set("bootstrap_password_plain", pwd)
        elif self.db.kv_get("bootstrap_password_plain"):
            # 已有用户后不再保留明文
            self.db.kv_set("bootstrap_password_plain", "")

    # ================================================================== #
    # 审计
    # ================================================================== #
    def audit(self, principal: Principal | None, action: str, **kw: Any) -> None:
        self.db.audit(
            action=action,
            username=principal.username if principal else kw.pop("username", "system"),
            user_id=principal.user_id if principal else None,
            vault_id=kw.get("vault_id", ""),
            rel_path=kw.get("rel_path", ""),
            detail=kw.get("detail", ""),
            ip=kw.get("ip", ""),
            result=kw.get("result", "ok"),
        )

    # ================================================================== #
    # 用户
    # ================================================================== #
    def _user_public(self, row: Any, *, with_rules: bool = False) -> dict:
        d = {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "status": row["status"],
            "root_vault": row["root_vault"],
            "must_change_password": bool(row["must_change_password"]),
            "note": row["note"],
            "created_at": row["created_at"],
            "last_login_at": row["last_login_at"],
        }
        if with_rules:
            d["rules"] = self.list_rules(row["id"])
        return d

    def list_users(self) -> list[dict]:
        rows = self.db.query("SELECT * FROM users ORDER BY id")
        return [self._user_public(r, with_rules=True) for r in rows]

    def get_user(self, user_id: int) -> dict:
        row = self.db.query_one("SELECT * FROM users WHERE id=?", (user_id,))
        if not row:
            raise ServiceError("用户不存在", 404, "not_found")
        return self._user_public(row, with_rules=True)

    def get_user_by_name(self, username: str) -> Any:
        return self.db.query_one("SELECT * FROM users WHERE username=?", (username,))

    def create_user(
        self,
        *,
        username: str,
        password: str,
        role: str = "editor",
        display_name: str = "",
        root_vault: str = "",
        note: str = "",
        must_change_password: bool = True,
        actor: str = "system",
        default_rules: list[dict] | None = None,
        issue_key: bool = True,
    ) -> dict:
        username = (username or "").strip()
        if not re.match(r"^[A-Za-z0-9_.\-]{3,32}$", username):
            raise ServiceError("用户名需 3-32 位，仅字母数字下划线点横线")
        if role not in ROLES:
            raise ServiceError(f"角色必须是 {sorted(ROLES)}")
        err = password_strength_error(password)
        if err:
            raise ServiceError(err)
        if self.get_user_by_name(username):
            raise ServiceError("用户名已存在", 409, "conflict")
        if not root_vault or not self.s.vault(root_vault):
            root_vault = self.s.default_vault_id()
        if not root_vault:
            raise ServiceError("尚未登记任何 Vault，请先在配置中添加", 400, "no_vault")
        uid = self.db.execute(
            "INSERT INTO users(username,display_name,role,status,root_vault,password_hash,"
            "must_change_password,note,created_at) VALUES(?,?,?,'active',?,?,?,?,?)",
            (
                username,
                display_name or username,
                role,
                root_vault,
                hash_password(password),
                1 if must_change_password else 0,
                note,
                time.time(),
            ),
        )
        rules = default_rules
        if rules is None:
            rules = [{"vault_id": root_vault, "path_prefix": "/", "can_read": True, "can_write": role in ("admin", "editor")}]
        for r in rules:
            try:
                self.upsert_rule(
                    uid,
                    vault_id=r["vault_id"],
                    path_prefix=r.get("path_prefix", "/"),
                    can_read=bool(r.get("can_read", True)),
                    can_write=bool(r.get("can_write", False)),
                )
            except ServiceError:
                continue
        self.db.audit(action="user.create", username=actor, detail=f"{username}/{role}")
        user = self.get_user(uid)
        if issue_key:
            # 每个用户开箱即用一把 32 位远程密钥，明文只在这里出现一次。
            try:
                user["api_key"] = self.issue_api_token(uid, name="default")
            except ServiceError:
                user["api_key"] = None
        return user

    def update_user(self, user_id: int, **fields: Any) -> dict:
        user = self.get_user(user_id)
        allowed = {"display_name", "role", "root_vault", "note", "status"}
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            if k == "role":
                if v not in ROLES:
                    raise ServiceError("非法角色")
                if user["role"] == "admin" and v != "admin":
                    self._assert_not_last_admin(user_id)
            if k == "status":
                if v not in STATUSES:
                    raise ServiceError("非法状态")
                if user["role"] == "admin" and v != "active":
                    self._assert_not_last_admin(user_id)
            if k == "root_vault" and v and not self.s.vault(v):
                raise ServiceError("Vault 不存在", 404, "not_found")
            sets.append(f"{k}=?")
            params.append(v)
        if sets:
            params.append(user_id)
            self.db.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", params)
        return self.get_user(user_id)

    def _assert_not_last_admin(self, user_id: int) -> None:
        row = self.db.query_one(
            "SELECT COUNT(*) AS n FROM users WHERE role='admin' AND status='active' AND id<>?", (user_id,)
        )
        if not row or row["n"] < 1:
            raise ServiceError("至少要保留一个启用状态的管理员", 409, "conflict")

    def set_password(self, user_id: int, password: str, *, must_change: bool = False) -> None:
        err = password_strength_error(password)
        if err:
            raise ServiceError(err)
        self.db.execute(
            "UPDATE users SET password_hash=?, must_change_password=?, failed_logins=0, locked_until=NULL WHERE id=?",
            (hash_password(password), 1 if must_change else 0, user_id),
        )

    def delete_user(self, user_id: int) -> None:
        user = self.get_user(user_id)
        if user["role"] == "admin":
            self._assert_not_last_admin(user_id)
        self.db.execute("DELETE FROM users WHERE id=?", (user_id,))
        self.db.audit(action="user.delete", username="admin", detail=user["username"])

    def suspend_user(self, user_id: int, suspended: bool = True) -> dict:
        """暂停 / 恢复服务。暂停后其会话、API Key、MCP 连接立即失效。"""
        status = "suspended" if suspended else "active"
        self.update_user(user_id, status=status)
        self.db.audit(
            action="user.suspend" if suspended else "user.resume",
            username="admin",
            detail=str(user_id),
        )
        return self.get_user(user_id)

    # ================================================================== #
    # 登录 / 令牌
    # ================================================================== #
    def login(self, username: str, password: str, *, ip: str = "") -> dict:
        row = self.get_user_by_name((username or "").strip())
        if not row:
            self.db.audit(action="auth.login", username=username, ip=ip, result="fail")
            raise ServiceError("用户名或口令错误", 401, "invalid_credentials")
        now = time.time()
        if row["locked_until"] and float(row["locked_until"]) > now:
            raise ServiceError("登录失败次数过多，请稍后再试", 429, "locked")
        if not verify_password(password, row["password_hash"]):
            fails = int(row["failed_logins"] or 0) + 1
            lock_min = int(self.s.auth_cfg.get("lockout_minutes", 10))
            max_fail = int(self.s.auth_cfg.get("max_login_failures", 8))
            locked = now + lock_min * 60 if fails >= max_fail else None
            self.db.execute(
                "UPDATE users SET failed_logins=?, locked_until=? WHERE id=?", (fails, locked, row["id"])
            )
            self.db.audit(action="auth.login", username=username, ip=ip, result="fail")
            raise ServiceError("用户名或口令错误", 401, "invalid_credentials")
        if row["status"] != "active":
            self.db.audit(action="auth.login", username=username, ip=ip, result="suspended")
            raise ServiceError("该账号服务已被暂停，请联系管理员", 403, "suspended")
        self.db.execute(
            "UPDATE users SET failed_logins=0, locked_until=NULL, last_login_at=? WHERE id=?", (now, row["id"])
        )
        ttl = int(self.s.auth_cfg.get("token_ttl_hours", 12)) * 3600
        token = sign_session(
            {"uid": row["id"], "u": row["username"], "r": row["role"], "v": row["root_vault"]},
            self.s.secret,
            ttl,
        )
        self.db.audit(action="auth.login", username=username, ip=ip)
        return {
            "token": token,
            "expires_in": ttl,
            "user": self._user_public(row, with_rules=True),
        }

    def principal_from_session(self, token: str) -> Principal:
        payload = verify_session(token, self.s.secret)
        if not payload:
            raise ServiceError("会话已失效，请重新登录", 401, "unauthorized")
        row = self.db.query_one("SELECT * FROM users WHERE id=?", (payload.get("uid"),))
        if not row:
            raise ServiceError("账号不存在", 401, "unauthorized")
        if row["status"] != "active":
            raise ServiceError("该账号服务已被暂停", 403, "suspended")
        return Principal(
            user_id=row["id"],
            username=row["username"],
            role=row["role"],
            root_vault=row["root_vault"],
            kind="session",
            display_name=row["display_name"],
        )

    def issue_api_token(self, user_id: int, name: str = "") -> dict:
        user = self.get_user(user_id)
        if user["status"] != "active":
            raise ServiceError("该账号服务已被暂停，无法签发密钥", 403, "suspended")
        plain, shown, h = new_api_token(self.s.auth_cfg.get("api_key_prefix", "kobs_"))
        tid = self.db.execute(
            "INSERT INTO api_tokens(user_id,name,prefix,token_hash,created_at) VALUES(?,?,?,?,?)",
            (user_id, name or "default", shown, h, time.time()),
        )
        self.db.audit(action="token.issue", username=user["username"], detail=shown)
        return {"id": tid, "token": plain, "prefix": shown, "name": name or "default"}

    def rotate_api_token(self, user_id: int, name: str = "default") -> dict:
        """作废该用户此前的有效密钥，签发一把新的 32 位密钥（明文只返回一次）。"""
        user = self.get_user(user_id)
        self.db.execute(
            "UPDATE api_tokens SET revoked=1 WHERE user_id=? AND revoked=0", (user_id,)
        )
        self.db.audit(action="token.rotate", username=user["username"], detail=name or "default")
        return self.issue_api_token(user_id, name or "default")

    def ensure_api_token(self, user_id: int, name: str = "default") -> dict | None:
        """没有有效密钥时补签一把；已有则返回 None（存量用户补发用）。"""
        row = self.db.query_one(
            "SELECT id FROM api_tokens WHERE user_id=? AND revoked=0 LIMIT 1", (user_id,)
        )
        if row:
            return None
        return self.issue_api_token(user_id, name or "default")

    def list_tokens(self, user_id: int | None = None) -> list[dict]:
        sql = "SELECT id,user_id,name,prefix,created_at,last_used_at,revoked FROM api_tokens"
        params: tuple = ()
        if user_id is not None:
            sql += " WHERE user_id=?"
            params = (user_id,)
        return [dict(r) for r in self.db.query(sql + " ORDER BY id DESC", params)]

    def revoke_token(self, token_id: int) -> None:
        self.db.execute("UPDATE api_tokens SET revoked=1 WHERE id=?", (token_id,))
        self.db.audit(action="token.revoke", username="admin", detail=str(token_id))

    def principal_from_api_key(self, plain: str) -> Principal:
        if not plain:
            raise ServiceError("缺少 API Key", 401, "unauthorized")
        row = self.db.query_one(
            "SELECT t.*, u.username, u.role, u.root_vault, u.status, u.display_name FROM api_tokens t"
            " JOIN users u ON u.id=t.user_id WHERE t.token_hash=?",
            (hash_token(plain),),
        )
        if not row or row["revoked"]:
            raise ServiceError("API Key 无效", 401, "unauthorized")
        if row["status"] != "active":
            raise ServiceError("该账号服务已被暂停", 403, "suspended")
        self.db.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?", (time.time(), row["id"]))
        return Principal(
            user_id=row["user_id"],
            username=row["username"],
            role=row["role"],
            root_vault=row["root_vault"],
            kind="api_key",
            display_name=row["display_name"],
        )

    # ================================================================== #
    # ACL
    # ================================================================== #
    def list_rules(self, user_id: int) -> list[dict]:
        rows = self.db.query("SELECT * FROM acl_rules WHERE user_id=? ORDER BY vault_id, path_prefix", (user_id,))
        return [
            {
                "id": r["id"],
                "vault_id": r["vault_id"],
                "path_prefix": r["path_prefix"],
                "can_read": bool(r["can_read"]),
                "can_write": bool(r["can_write"]),
            }
            for r in rows
        ]

    def upsert_rule(
        self,
        user_id: int,
        *,
        vault_id: str,
        path_prefix: str = "/",
        can_read: bool = True,
        can_write: bool = False,
    ) -> dict:
        self.get_user(user_id)
        if not self.s.vault(vault_id):
            raise ServiceError("Vault 不存在", 404, "not_found")
        try:
            prefix = norm_vpath(path_prefix)
        except PathEscapeError as exc:
            raise ServiceError(str(exc)) from exc
        if can_write and not can_read:
            raise ServiceError("写权限必须同时具备读权限")
        now = time.time()
        self.db.execute(
            "INSERT INTO acl_rules(user_id,vault_id,path_prefix,can_read,can_write,created_at)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,vault_id,path_prefix) DO UPDATE SET"
            " can_read=excluded.can_read, can_write=excluded.can_write",
            (user_id, vault_id, prefix, 1 if can_read else 0, 1 if can_write else 0, now),
        )
        self.db.audit(
            action="acl.upsert",
            username="admin",
            vault_id=vault_id,
            rel_path=prefix,
            detail=f"user={user_id} r={int(can_read)} w={int(can_write)}",
        )
        return {
            "vault_id": vault_id,
            "path_prefix": prefix,
            "can_read": can_read,
            "can_write": can_write,
        }

    def delete_rule(self, user_id: int, rule_id: int) -> None:
        self.db.execute("DELETE FROM acl_rules WHERE id=? AND user_id=?", (rule_id, user_id))
        self.db.audit(action="acl.delete", username="admin", detail=f"user={user_id} rule={rule_id}")

    def permission_map(self, principal: Principal) -> dict[tuple[str, str], tuple[bool, bool]]:
        """返回 {(vault_id, prefix): (read, write)}；admin 用通配。"""
        if principal.is_admin:
            return {("*", "/"): (True, True)}
        rows = self.db.query("SELECT * FROM acl_rules WHERE user_id=?", (principal.user_id,))
        return {(r["vault_id"], r["path_prefix"]): (bool(r["can_read"]), bool(r["can_write"])) for r in rows}

    def can(self, principal: Principal, vault_id: str, vpath: str, mode: str = "read") -> bool:
        if principal.is_admin:
            return True
        try:
            v = self._vn(vpath)
        except PathEscapeError:
            return False
        rows = self.db.query(
            "SELECT path_prefix, can_read, can_write FROM acl_rules WHERE user_id=? AND vault_id=?",
            (principal.user_id, vault_id),
        )
        best: Any = None
        best_len = -1
        for r in rows:
            if is_under(v, r["path_prefix"]) and len(r["path_prefix"]) > best_len:
                best, best_len = r, len(r["path_prefix"])
        if best is None:
            return False
        return bool(best["can_write"]) if mode == "write" else bool(best["can_read"])

    def visible_vaults(self, principal: Principal) -> list[str]:
        if principal.is_admin:
            return [v.id for v in self.s.vaults() if v.enabled]
        rows = self.db.query("SELECT DISTINCT vault_id FROM acl_rules WHERE user_id=? AND can_read=1", (principal.user_id,))
        ids = {r["vault_id"] for r in rows}
        return [v.id for v in self.s.vaults() if v.enabled and v.id in ids]

    def allowed_prefixes(self, principal: Principal, vault_id: str) -> list[str]:
        if principal.is_admin:
            return ["/"]
        rows = self.db.query(
            "SELECT path_prefix FROM acl_rules WHERE user_id=? AND vault_id=? AND can_read=1",
            (principal.user_id, vault_id),
        )
        return [r["path_prefix"] for r in rows]

    def require(self, principal: Principal, vault_id: str, vpath: str, mode: str = "read") -> VaultConfig:
        vault = self.s.vault(vault_id)
        if not vault or not vault.enabled:
            raise ServiceError("Vault 不存在或已停用", 404, "not_found")
        if not self.can(principal, vault_id, vpath, mode):
            raise ServiceError(
                f"无权{'写入' if mode == 'write' else '读取'}该目录", 403, "forbidden"
            )
        return vault

    # ================================================================== #
    # 文件系统操作（虚拟根 = Vault 根，永不暴露真实路径）
    # ================================================================== #
    def vault_root_display(self, principal: Principal) -> dict:
        """给前端用的"我的根目录"视图。"""
        vid = principal.root_vault or self.s.default_vault_id()
        vault = self.s.vault(vid)
        return {
            "vault_id": vid if vault else "",
            "label": (vault.name if vault else "未分配"),
            "virtual_root": "/",
        }

    def _fs(self, vault: VaultConfig, vpath: str) -> Path:
        try:
            return vpath_to_fs(vault.path, vpath)
        except PathEscapeError as exc:
            raise ServiceError("路径非法", 400, "bad_path") from exc

    @staticmethod
    def _vn(vpath: str) -> str:
        """归一化虚拟路径，越界统一转成 400 业务异常。"""
        try:
            return norm_vpath(vpath)
        except PathEscapeError as exc:
            raise ServiceError(f"路径非法：{exc}", 400, "bad_path") from exc

    def list_dir(self, principal: Principal, vault_id: str, vpath: str = "/") -> dict:
        v = self._vn(vpath)
        vault = self.require(principal, vault_id, v, "read")
        fs_dir = self._fs(vault, v)
        if not fs_dir.exists():
            raise ServiceError("目录不存在", 404, "not_found")
        if not fs_dir.is_dir():
            raise ServiceError("不是目录", 400, "not_dir")
        exclude = {d.lower() for d in self.s.index_cfg.get("exclude_dirs", [])}
        entries: list[dict] = []
        try:
            children = sorted(fs_dir.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError as exc:
            raise ServiceError(f"目录不可读: {exc}", 500, "io_error") from exc
        for child in children:
            name = child.name
            if name.startswith(".") or name.lower() in exclude:
                if not principal.is_admin and name not in (".obsidian",):
                    continue
                if name.lower() in exclude:
                    continue
            if child.name.startswith("."):
                continue
            child_v = join_vpath(v, name)
            is_dir = child.is_dir()
            can_r = self.can(principal, vault_id, child_v, "read")
            if not can_r:
                continue
            entries.append(
                {
                    "name": name,
                    "path": child_v,
                    "type": "dir" if is_dir else "file",
                    "size": 0 if is_dir else child.stat().st_size,
                    "mtime": child.stat().st_mtime,
                    "can_read": True,
                    "can_write": self.can(principal, vault_id, child_v, "write"),
                }
            )
        return {"vault_id": vault_id, "path": v, "entries": entries}

    def tree(self, principal: Principal, vault_id: str, depth: int = 2) -> dict:
        """受限深度的目录树，用于权限配置界面选择目录。"""
        vault = self.s.vault(vault_id)
        if not vault:
            raise ServiceError("Vault 不存在", 404, "not_found")
        if not principal.is_admin and vault_id not in self.visible_vaults(principal):
            raise ServiceError("无权访问该 Vault", 403, "forbidden")
        exclude = {d.lower() for d in self.s.index_cfg.get("exclude_dirs", [])}

        def walk(vpath: str, level: int) -> list[dict]:
            fs_dir = self._fs(vault, vpath)
            out: list[dict] = []
            if level <= 0 or not fs_dir.is_dir():
                return out
            try:
                kids = sorted([p for p in fs_dir.iterdir() if p.is_dir()], key=lambda p: p.name.lower())
            except OSError:
                return out
            for p in kids:
                if p.name.startswith(".") or p.name.lower() in exclude:
                    continue
                child_v = join_vpath(vpath, p.name)
                out.append({"path": child_v, "name": p.name, "children": walk(child_v, level - 1)})
            return out

        return {"vault_id": vault_id, "name": vault.name, "children": walk("/", depth)}

    def read_note(self, principal: Principal, vault_id: str, vpath: str, *, ip: str = "") -> dict:
        v = self._vn(vpath)
        vault = self.require(principal, vault_id, v, "read")
        fs = self._fs(vault, v)
        if not fs.exists() or not fs.is_file():
            raise ServiceError("文件不存在", 404, "not_found")
        if fs.suffix.lower() not in NOTE_EXTS:
            raise ServiceError("仅支持笔记类文件", 400, "bad_type")
        try:
            st = fs.stat()
            if st.st_size > MAX_WRITE_BYTES:
                raise ServiceError("文件过大", 413, "too_large")
            content = fs.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ServiceError(f"读取失败: {exc}", 500, "io_error") from exc
        note = parse_note(content, fs.stem) if fs.suffix.lower() != ".canvas" else None
        self.audit(principal, "note.read", vault_id=vault_id, rel_path=v, ip=ip)
        return {
            "vault_id": vault_id,
            "path": v,
            "name": fs.name,
            "content": content,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "sha1": self.index.note_row(vault_id, v).get("sha1") if self.index.note_row(vault_id, v) else "",
            "title": note.title if note else fs.stem,
            "tags": note.tags if note else [],
            "summary": make_summary(note.body) if note else "",
            "can_write": self.can(principal, vault_id, v, "write"),
        }

    def write_note(
        self,
        principal: Principal,
        vault_id: str,
        vpath: str,
        content: str,
        *,
        mode: str = "overwrite",
        create_parents: bool = True,
        ip: str = "",
    ) -> dict:
        v = self._vn(vpath)
        vault = self.require(principal, vault_id, v, "write")
        if not v.endswith(tuple(NOTE_EXTS)):
            raise ServiceError(f"仅允许写入 {sorted(NOTE_EXTS)}", 400, "bad_type")
        if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
            raise ServiceError("内容过大（上限 8MB）", 413, "too_large")
        fs = self._fs(vault, v)
        existed = fs.exists()
        if mode not in ("overwrite", "append", "create_only"):
            raise ServiceError("mode 必须是 overwrite/append/create_only")
        if mode == "create_only" and existed:
            raise ServiceError("文件已存在", 409, "conflict")
        # 写入闸门：非直写身份必须过「检索→分析→执行→审核→人工」五节点
        pipe = self.pipeline_gate(principal, "write" if existed else "create")
        if pipe is not None:
            return pipe.submit_write(principal, vault_id, v, content, mode=mode, ip=ip)
        try:
            fs.parent.mkdir(parents=True, exist_ok=True) if create_parents else None
            if mode == "append" and existed:
                with open(fs, "a", encoding="utf-8") as f:
                    f.write(content)
            else:
                fs.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise ServiceError(f"写入失败: {exc}", 500, "io_error") from exc
        self._reindex_file(vault, v)
        self.audit(
            principal,
            "note.write" if existed else "note.create",
            vault_id=vault_id,
            rel_path=v,
            detail=f"{mode}/{len(content)}B",
            ip=ip,
        )
        return {"vault_id": vault_id, "path": v, "created": not existed, "size": fs.stat().st_size}

    def delete_note(self, principal: Principal, vault_id: str, vpath: str, *, ip: str = "") -> dict:
        v = self._vn(vpath)
        vault = self.require(principal, vault_id, v, "write")
        fs = self._fs(vault, v)
        if not fs.exists():
            raise ServiceError("文件不存在", 404, "not_found")
        if fs.is_dir():
            raise ServiceError("不支持删除目录", 400, "is_dir")
        pipe = self.pipeline_gate(principal, "delete")
        if pipe is not None:
            return pipe.submit_delete(principal, vault_id, v, ip=ip)
        try:
            fs.unlink()
        except OSError as exc:
            raise ServiceError(f"删除失败: {exc}", 500, "io_error") from exc
        self.db.execute("DELETE FROM notes WHERE vault_id=? AND rel_path=?", (vault_id, v))
        self.db.execute("DELETE FROM notes_fts WHERE vault_id=? AND rel_path=?", (vault_id, v))
        self._refresh_count(vault_id)
        self.audit(principal, "note.delete", vault_id=vault_id, rel_path=v, ip=ip)
        return {"deleted": True, "path": v}

    def move_note(self, principal: Principal, vault_id: str, src: str, dst: str, *, ip: str = "") -> dict:
        s = self._vn(src)
        d = self._vn(dst)
        vault = self.require(principal, vault_id, s, "write")
        self.require(principal, vault_id, d, "write")
        fs_src = self._fs(vault, s)
        fs_dst = self._fs(vault, d)
        if not fs_src.exists():
            raise ServiceError("源文件不存在", 404, "not_found")
        if fs_dst.exists():
            raise ServiceError("目标已存在", 409, "conflict")
        pipe = self.pipeline_gate(principal, "move")
        if pipe is not None:
            return pipe.submit_move(principal, vault_id, s, d, ip=ip)
        fs_dst.parent.mkdir(parents=True, exist_ok=True)
        fs_src.replace(fs_dst)
        self._reindex_file(vault, d)
        self.db.execute("DELETE FROM notes WHERE vault_id=? AND rel_path=?", (vault_id, s))
        self.db.execute("DELETE FROM notes_fts WHERE vault_id=? AND rel_path=?", (vault_id, s))
        self._refresh_count(vault_id)
        self.audit(principal, "note.move", vault_id=vault_id, rel_path=s, detail=d, ip=ip)
        return {"moved": True, "from": s, "to": d}

    def mkdir(self, principal: Principal, vault_id: str, vpath: str) -> dict:
        v = self._vn(vpath)
        vault = self.require(principal, vault_id, v, "write")
        fs = self._fs(vault, v)
        fs.mkdir(parents=True, exist_ok=True)
        self.audit(principal, "dir.create", vault_id=vault_id, rel_path=v)
        return {"path": v, "created": True}

    def _reindex_file(self, vault: VaultConfig, vpath: str) -> None:
        """单文件增量索引。"""
        fs = self._fs(vault, vpath)
        if not fs.exists():
            return
        row = self.index.note_row(vault.id, vpath)
        st = fs.stat()
        if row and abs(row["mtime"] - st.st_mtime) < 0.001 and row["size"] == st.st_size:
            return
        self.index.reindex(vault)

    def _refresh_count(self, vault_id: str) -> None:
        """删除/移动后同步库内笔记计数，避免概览数字滞后。"""
        row = self.db.query_one("SELECT COUNT(*) AS n FROM notes WHERE vault_id=?", (vault_id,))
        self.db.execute(
            "INSERT INTO vault_state(vault_id,note_count,status) VALUES(?,?,'ok')"
            " ON CONFLICT(vault_id) DO UPDATE SET note_count=excluded.note_count",
            (vault_id, row["n"] if row else 0),
        )

    def search(
        self,
        principal: Principal,
        query: str,
        *,
        vault_id: str = "",
        limit: int = 20,
    ) -> list[dict]:
        vids = self.visible_vaults(principal)
        if vault_id:
            if vault_id not in vids:
                raise ServiceError("无权访问该 Vault", 403, "forbidden")
            vids = [vault_id]
        pairs = [(v, p) for v in vids for p in self.allowed_prefixes(principal, v)]
        if principal.is_admin:
            pairs = None  # type: ignore[assignment]
        return self.index.search(query, vault_ids=vids, allowed_prefixes=pairs, limit=limit)

    # ================================================================== #
    # 概览
    # ================================================================== #
    def overview(self, principal: Principal) -> dict:
        vaults = []
        for v in self.s.vaults():
            if not principal.is_admin and v.id not in self.visible_vaults(principal):
                continue
            st = self.index.state(v.id)
            vaults.append(
                {
                    "id": v.id,
                    "name": v.name,
                    "alias": v.alias,
                    "description": v.description,
                    "enabled": v.enabled,
                    "is_root": v.id == (principal.root_vault or self.s.default_vault_id()),
                    "note_count": st.get("note_count", 0),
                    "last_index_at": st.get("last_index_at"),
                    "last_sync_at": st.get("last_sync_at"),
                    "last_commit": st.get("last_commit", ""),
                    "status": st.get("status", "unindexed"),
                    "git_remote": bool((v.git or {}).get("remote")),
                }
            )
        counts = {}
        for r in self.db.query("SELECT status, COUNT(*) AS n FROM users GROUP BY status"):
            counts[r["status"]] = r["n"]
        issues = self.db.query_one("SELECT COUNT(*) AS n FROM maintenance_issues WHERE resolved=0")
        return {
            "vaults": vaults,
            "users": {"total": sum(counts.values()), "active": counts.get("active", 0), "suspended": counts.get("suspended", 0)},
            "open_issues": issues["n"] if issues else 0,
            "server_time": time.time(),
            "root": self.vault_root_display(principal),
        }
