"""基于 dulwich 的 Git 同步（纯 Python，不依赖本机 git 可执行文件）。

支持：初始化仓库、暂存并提交本地变更、从远端拉取（仅快进）、推送到远端、
读取提交历史。远端凭据使用 URL 内嵌（如 https://user:token@host/repo.git）
或本机凭据管理器；后台不打印 URL 中的敏感信息。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # dulwich 为可选依赖，缺失时功能降级而不是服务崩溃
    from dulwich import porcelain
    from dulwich.errors import GitProtocolError, NotGitRepository
    from dulwich.repo import Repo
    from dulwich.objects import Commit

    HAS_DULWICH = True
except Exception:  # pragma: no cover
    HAS_DULWICH = False
    porcelain = None  # type: ignore
    Repo = None  # type: ignore
    GitProtocolError = Exception  # type: ignore
    NotGitRepository = Exception  # type: ignore
    Commit = None  # type: ignore

from .settings import Settings, VaultConfig


@dataclass
class SyncReport:
    vault_id: str
    ok: bool = True
    committed: bool = False
    commit_id: str = ""
    pulled: bool = False
    pushed: bool = False
    ahead: int = 0
    changed_files: int = 0
    message: str = ""
    errors: list[str] = field(default_factory=list)
    at: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {
            "vault_id": self.vault_id,
            "ok": self.ok,
            "committed": self.committed,
            "commit": self.commit_id[:10],
            "pulled": self.pulled,
            "pushed": self.pushed,
            "changed_files": self.changed_files,
            "message": self.message,
            "errors": self.errors,
            "at": self.at,
        }


def _mask(url: str) -> str:
    if not url:
        return ""
    if "@" in url and "://" in url:
        scheme, rest = url.split("://", 1)
        if "@" in rest:
            cred, host = rest.split("@", 1)
            user = cred.split(":", 1)[0]
            return f"{scheme}://{user}:***@{host}"
    return url


class GitSync:
    def __init__(self, settings: Settings):
        self.s = settings

    # ---------------- 基础 ----------------
    def available(self) -> bool:
        return HAS_DULWICH

    def repo_path(self, vault: VaultConfig) -> Path:
        return Path(vault.path)

    def is_repo(self, vault: VaultConfig) -> bool:
        return (Path(vault.path) / ".git").exists()

    def ensure_repo(self, vault: VaultConfig) -> dict:
        """无仓库则初始化；返回 {initialized, branch, remote}。"""
        if not HAS_DULWICH:
            return {"initialized": False, "error": "dulwich 未安装"}
        path = self.repo_path(vault)
        path.mkdir(parents=True, exist_ok=True)
        created = False
        if not self.is_repo(vault):
            porcelain.init(str(path))
            created = True
            gi = path / ".gitignore"
            if not gi.exists():
                gi.write_text(
                    "# kObsidian 自动生成\n"
                    ".obsidian/workspace.json\n"
                    ".obsidian/workspace-mobile.json\n"
                    ".trash/\n.DS_Store\nThumbs.db\n",
                    encoding="utf-8",
                )
        cfg = vault.git or {}
        branch = cfg.get("branch") or self.s.git_cfg.get("default_branch", "main")
        remote = cfg.get("remote") or ""
        if remote:
            try:
                porcelain.set_remote_url(str(path), remote, name=b"origin")
            except Exception as exc:  # 已有不同远端等
                return {"initialized": created, "branch": branch, "remote": _mask(remote), "warning": str(exc)}
        return {"initialized": created, "branch": branch, "remote": _mask(remote)}

    def head(self, vault: VaultConfig) -> str:
        if not self.is_repo(vault):
            return ""
        try:
            with Repo(str(vault.path)) as r:
                return r.head().decode()
        except Exception:
            return ""

    def status(self, vault: VaultConfig) -> dict:
        if not HAS_DULWICH or not self.is_repo(vault):
            return {"is_repo": False, "dirty": False, "staged": [], "unstaged": [], "untracked": []}
        try:
            st = porcelain.status(str(vault.path))
            staged = list(st.staged.get("add", [])) + list(st.staged.get("delete", [])) + list(st.staged.get("modify", []))
            unstaged = list(st.unstaged)
            untracked = list(st.untracked)
            dirty = bool(staged or unstaged or untracked)
            return {
                "is_repo": True,
                "dirty": dirty,
                "staged": staged[:200],
                "unstaged": unstaged[:200],
                "untracked": untracked[:200],
                "changed_count": len(set(staged) | set(unstaged) | set(untracked)),
                "head": self.head(vault)[:10],
            }
        except Exception as exc:
            return {"is_repo": True, "dirty": False, "error": str(exc)}

    # ---------------- 提交 ----------------
    def commit_all(self, vault: VaultConfig, message: str) -> SyncReport:
        rep = SyncReport(vault_id=vault.id)
        if not HAS_DULWICH:
            rep.ok, rep.message = False, "dulwich 未安装"
            return rep
        if not self.is_repo(vault):
            self.ensure_repo(vault)
        path = str(self.repo_path(vault))
        try:
            st = porcelain.status(path)
            files = (
                list(st.unstaged)
                + list(st.untracked)
                + list(st.staged.get("add", []))
                + list(st.staged.get("delete", []))
                + list(st.staged.get("modify", []))
            )
            if not files:
                rep.message = "无变更"
                return rep
            porcelain.add(path, paths=None)
            name = self.s.git_cfg.get("author_name", "kObsidian")
            mail = self.s.git_cfg.get("author_email", "kobs@localhost")
            ident = f"{name} <{mail}>".encode()
            try:
                cid = porcelain.commit(path, message=message.encode("utf-8"), author=ident, committer=ident)
            except Exception as exc:
                # 首次提交（HEAD 指向不存在的分支）时，先设置 HEAD 再重试
                branch = (vault.git or {}).get("branch") or self.s.git_cfg.get("default_branch", "main")
                with Repo(path) as r:
                    r.refs.set_symbolic_ref(b"HEAD", f"refs/heads/{branch}".encode())
                cid = porcelain.commit(path, message=message.encode("utf-8"), author=ident, committer=ident)
                if not cid:
                    raise exc
            rep.committed = True
            rep.changed_files = len(set(files))
            rep.commit_id = cid.decode() if isinstance(cid, bytes) else str(cid)
            rep.message = f"提交 {len(set(files))} 个文件"
        except Exception as exc:
            rep.ok = False
            rep.errors.append(f"提交失败: {exc}")
            rep.message = "提交失败"
        return rep

    # ---------------- 远端 ----------------
    def _remote(self, vault: VaultConfig) -> str:
        return ((vault.git or {}).get("remote") or "").strip()

    def _refspec(self, vault: VaultConfig) -> str:
        branch = (vault.git or {}).get("branch") or self.s.git_cfg.get("default_branch", "main")
        return f"refs/heads/{branch}:refs/heads/{branch}"

    def pull(self, vault: VaultConfig) -> SyncReport:
        rep = SyncReport(vault_id=vault.id)
        remote = self._remote(vault)
        if not remote:
            rep.ok, rep.message = False, "未配置远端"
            return rep
        if not HAS_DULWICH:
            rep.ok, rep.message = False, "dulwich 未安装"
            return rep
        if not self.is_repo(vault):
            self.ensure_repo(vault)
        path = str(self.repo_path(vault))
        branch = (vault.git or {}).get("branch") or self.s.git_cfg.get("default_branch", "main")
        try:
            # 本地有未提交变更时先提交，避免拉取冲突
            st = self.status(vault)
            if st.get("dirty"):
                self.commit_all(vault, "kobs: 拉取前自动提交")
            result = porcelain.pull(
                path,
                remote_location=remote,
                refspecs=[self._refspec(vault)],
                fast_forward=True,
            )
            rep.pulled = True
            rep.message = "已拉取远端更新"
            if isinstance(result, dict):
                rep.message = result.get("msg", rep.message) or rep.message
            # HEAD 若未指向分支，修正
            with Repo(path) as r:
                try:
                    r.refs.set_symbolic_ref(b"HEAD", f"refs/heads/{branch}".encode())
                except Exception:
                    pass
            rep.commit_id = self.head(vault)
        except Exception as exc:
            text = str(exc)
            if "not a simple fast-forward" in text or "diverged" in text:
                rep.ok = False
                rep.message = "本地与远端分叉，需人工处理"
            elif "not found" in text.lower() or "does not appear to be a git repository" in text.lower():
                rep.ok = False
                rep.message = "远端仓库不存在或无权限"
            else:
                rep.ok = False
                rep.message = "拉取失败"
            rep.errors.append(text[:500])
        return rep

    def push(self, vault: VaultConfig) -> SyncReport:
        rep = SyncReport(vault_id=vault.id)
        remote = self._remote(vault)
        if not remote:
            rep.ok, rep.message = False, "未配置远端"
            return rep
        if not HAS_DULWICH:
            rep.ok, rep.message = False, "dulwich 未安装"
            return rep
        path = str(self.repo_path(vault))
        try:
            porcelain.push(path, remote_location=remote, refspecs=[self._refspec(vault)])
            rep.pushed = True
            rep.message = "已推送到远端"
            rep.commit_id = self.head(vault)
        except Exception as exc:
            rep.ok = False
            rep.message = "推送失败"
            rep.errors.append(str(exc)[:500])
        return rep

    def sync(self, vault: VaultConfig, *, commit: bool = True, pull: bool = True, push: bool = True, message: str = "") -> SyncReport:
        """完整同步流程：提交本地 -> 拉取 -> 推送。"""
        rep = SyncReport(vault_id=vault.id)
        if not HAS_DULWICH:
            rep.ok, rep.message = False, "dulwich 未安装"
            return rep
        try:
            if not self.is_repo(vault):
                self.ensure_repo(vault)
            if pull and self._remote(vault):
                p = self.pull(vault)
                rep.pulled = p.pulled
                rep.errors += p.errors
                if not p.ok and p.errors:
                    rep.ok = False
            if commit:
                c = self.commit_all(vault, message or time.strftime("kobs: 自动同步 %Y-%m-%d %H:%M"))
                rep.committed = c.committed
                rep.commit_id = c.commit_id or rep.commit_id
                rep.changed_files = c.changed_files
                rep.errors += c.errors
            if push and self._remote(vault):
                ps = self.push(vault)
                rep.pushed = ps.pushed
                rep.errors += ps.errors
                if not ps.ok:
                    rep.ok = False
            rep.message = "；".join(
                [
                    x
                    for x in [
                        "已拉取" if rep.pulled else "",
                        f"已提交{rep.changed_files}个文件" if rep.committed else "",
                        "已推送" if rep.pushed else "",
                    ]
                    if x
                ]
            ) or rep.message or "无变化"
        except Exception as exc:
            rep.ok = False
            rep.errors.append(str(exc)[:500])
            rep.message = "同步异常"
        return rep

    def log(self, vault: VaultConfig, limit: int = 20) -> list[dict]:
        if not HAS_DULWICH or not self.is_repo(vault):
            return []
        out: list[dict] = []
        try:
            with Repo(str(vault.path)) as r:
                head = r.head()
                walker = r.get_walker(include=[head], max_entries=limit)
                for entry in walker:
                    c = entry.commit
                    msg = c.message.decode("utf-8", errors="replace").strip()
                    out.append(
                        {
                            "id": c.id.decode(),
                            "short": c.id.decode()[:10],
                            "message": msg.splitlines()[0][:200] if msg else "",
                            "author": c.author.decode("utf-8", errors="replace"),
                            "time": c.commit_time,
                        }
                    )
        except Exception:
            return out
        return out

    def info(self, vault: VaultConfig) -> dict:
        cfg = vault.git or {}
        st = self.status(vault)
        return {
            "vault_id": vault.id,
            "is_repo": self.is_repo(vault),
            "remote_configured": bool(self._remote(vault)),
            "remote": _mask(self._remote(vault)),
            "branch": cfg.get("branch") or self.s.git_cfg.get("default_branch", "main"),
            "dirty": st.get("dirty", False),
            "changed_count": st.get("changed_count", 0),
            "head": st.get("head", ""),
            "auto_sync": bool(cfg.get("auto_commit", self.s.git_cfg.get("auto_commit", True))),
        }
