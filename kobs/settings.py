"""配置加载与全局路径。

配置优先级：环境变量 > config.yaml > 内置默认值。

要点：
1. ``vaults`` 里登记的是**真实本机路径**，该信息只存在于配置文件与进程内存；
   管理界面与所有对外 API 只使用 ``vault_id`` 与**虚拟路径**，永不回显真实路径。
2. 所有可写状态（SQLite、索引、日志）落在 ``data_dir``，默认为仓库内 ``data/``。
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.yaml"

DEFAULTS: dict[str, Any] = {
    "server": {
        "host": "127.0.0.1",
        "port": 8989,
        "base_url": "http://127.0.0.1:8989",
        "allow_origin": [],
        "workers": 1,
    },
    "data_dir": "data",
    "admin": {
        # 首次启动时创建的内置管理员；登录后应立即改密
        "username": "admin",
        "initial_password": "kobs-admin",
    },
    "auth": {
        "token_ttl_hours": 12,
        "api_key_prefix": "kobs_",
        "secret_env": "KOBS_SECRET",
        "max_login_failures": 8,
        "lockout_minutes": 10,
    },
    "index": {
        "include_ext": [".md", ".markdown", ".txt", ".canvas"],
        "exclude_dirs": [".git", ".obsidian", ".trash", "node_modules", ".venv", "__pycache__"],
        "max_file_bytes": 2_000_000,
    },
    "git": {
        "enabled": True,
        "author_name": "kObsidian",
        "author_email": "kobs@localhost",
        "auto_commit": True,
        "auto_pull": True,
        "auto_push": True,
        "interval_minutes": 15,
        "default_branch": "main",
    },
    "maintenance": {
        "enabled": True,
        "interval_minutes": 60,
        "stale_days": 180,
        "checks": [
            "broken_links",
            "orphan_notes",
            "empty_notes",
            "duplicate_titles",
            "missing_frontmatter",
            "untagged",
            "stale_notes",
        ],
    },
    "ai": {
        "enabled": True,
        "provider": "heuristic",  # heuristic | openai
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_env": "KOBS_AI_KEY",
        "max_chars": 6000,
        "batch_size": 5,
        "write_back": False,
        "interval_minutes": 30,
    },
    "orchestrator": {
        "enabled": True,
        "webhook_url": "",
        "webhook_secret_env": "KOBS_WEBHOOK_SECRET",
        "manifest_version": "1.0",
    },
    "pipeline": {
        # 写入 / 重新编排是否必须经过「检索 → 分析 → 执行 → 审核 → 人工」五节点流程
        "enabled": True,
        "mode": "auto",  # auto（执行节点直接落盘，审核否决自动回滚）| strict（执行只出 diff，人工批准才落盘）| off
        "bypass_roles": ["admin"],  # 这些角色直写，便于运维与修数据
        "gate_actions": ["write", "create", "move", "delete"],  # 需要走流程的动作
        "auto_approve_max_risk": "low",  # 风险不高于此等级才可由流程自动放行
        "review_min_score": 60,  # 审核评分低于该值即 reject
        "max_evidence": 6,  # 检索节点最多召回多少条证据
    },
    "vaults": [],
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class VaultConfig:
    id: str
    name: str
    path: Path
    alias: str = "/"
    description: str = ""
    enabled: bool = True
    git: dict = field(default_factory=dict)
    ai: dict = field(default_factory=dict)
    maintenance: dict = field(default_factory=dict)

    @property
    def root(self) -> Path:
        return self.path


@dataclass
class Settings:
    raw: dict
    config_path: Path

    # ---- 基础 ----
    @property
    def base_dir(self) -> Path:
        return BASE_DIR

    @property
    def data_dir(self) -> Path:
        d = Path(self.raw["data_dir"])
        if not d.is_absolute():
            d = BASE_DIR / d
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kobs.db"

    @property
    def log_dir(self) -> Path:
        d = self.data_dir / "logs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def web_dir(self) -> Path:
        return BASE_DIR / "kobs" / "web"

    @property
    def server(self) -> dict:
        return self.raw["server"]

    @property
    def index_cfg(self) -> dict:
        return self.raw["index"]

    @property
    def git_cfg(self) -> dict:
        return self.raw["git"]

    @property
    def maintenance_cfg(self) -> dict:
        return self.raw["maintenance"]

    @property
    def ai_cfg(self) -> dict:
        return self.raw["ai"]

    @property
    def auth_cfg(self) -> dict:
        return self.raw["auth"]

    @property
    def orchestrator_cfg(self) -> dict:
        return self.raw["orchestrator"]

    @property
    def pipeline_cfg(self) -> dict:
        return self.raw.get("pipeline", {})

    # ---- 密钥 ----
    @property
    def secret(self) -> bytes:
        env_name = self.raw["auth"].get("secret_env", "KOBS_SECRET")
        val = os.environ.get(env_name)
        if val:
            return val.encode("utf-8")
        f = self.data_dir / "secret.key"
        if f.exists():
            return f.read_bytes()
        import secrets as _secrets

        key = _secrets.token_bytes(48)
        f.write_bytes(key)
        try:
            os.chmod(f, 0o600)
        except OSError:
            pass
        return key

    # ---- Vault ----
    def vaults(self) -> list[VaultConfig]:
        out: list[VaultConfig] = []
        for item in self.raw.get("vaults") or []:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "").strip()
            p = item.get("path")
            if not vid or not p:
                continue
            raw_path = Path(os.path.expandvars(str(p)))
            out.append(
                VaultConfig(
                    id=vid,
                    name=item.get("name") or vid,
                    path=raw_path,
                    alias=item.get("alias") or "/",
                    description=item.get("description") or "",
                    enabled=bool(item.get("enabled", True)),
                    git=item.get("git") or {},
                    ai=item.get("ai") or {},
                    maintenance=item.get("maintenance") or {},
                )
            )
        return out

    def vault(self, vault_id: str) -> VaultConfig | None:
        for v in self.vaults():
            if v.id == vault_id:
                return v
        return None

    def default_vault_id(self) -> str:
        vs = [v for v in self.vaults() if v.enabled]
        if not vs:
            return ""
        for v in vs:
            if v.alias == "/":
                return v.id
        return vs[0].id

    def reload(self) -> None:
        self.raw = load_config(self.config_path).raw


_SINGLETON: Settings | None = None


def load_config(path: str | Path | None = None) -> Settings:
    p = Path(path) if path else DEFAULT_CONFIG_PATH
    data: dict = {}
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    merged = _deep_merge(DEFAULTS, data)
    # 环境变量覆盖
    if os.environ.get("KOBS_PORT"):
        merged["server"]["port"] = int(os.environ["KOBS_PORT"])
    if os.environ.get("KOBS_HOST"):
        merged["server"]["host"] = os.environ["KOBS_HOST"]
    if os.environ.get("KOBS_DATA_DIR"):
        merged["data_dir"] = os.environ["KOBS_DATA_DIR"]
    if os.environ.get("KOBS_BASE_URL"):
        merged["server"]["base_url"] = os.environ["KOBS_BASE_URL"]
    return Settings(raw=merged, config_path=p)


def get_settings(path: str | Path | None = None, refresh: bool = False) -> Settings:
    global _SINGLETON
    if _SINGLETON is None or refresh or path is not None:
        _SINGLETON = load_config(path)
    return _SINGLETON


SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fa5]{1,64}$")


def is_safe_id(value: str) -> bool:
    return bool(value) and bool(SAFE_ID_RE.match(value))
