"""SQLite 存储层：用户、令牌、权限、索引、任务、审计、维护问题。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    username            TEXT NOT NULL UNIQUE,
    display_name        TEXT NOT NULL DEFAULT '',
    role                TEXT NOT NULL DEFAULT 'editor',      -- admin | editor | viewer | agent
    status              TEXT NOT NULL DEFAULT 'active',      -- active | suspended
    root_vault          TEXT NOT NULL DEFAULT '',            -- 该用户的虚拟根目录映射到哪个 vault
    password_hash       TEXT NOT NULL DEFAULT '',
    must_change_password INTEGER NOT NULL DEFAULT 0,
    note                TEXT NOT NULL DEFAULT '',
    created_at          REAL NOT NULL,
    last_login_at       REAL,
    failed_logins       INTEGER NOT NULL DEFAULT 0,
    locked_until        REAL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name          TEXT NOT NULL DEFAULT '',
    prefix        TEXT NOT NULL DEFAULT '',
    token_hash    TEXT NOT NULL UNIQUE,
    created_at    REAL NOT NULL,
    last_used_at  REAL,
    revoked       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS acl_rules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    vault_id     TEXT NOT NULL,
    path_prefix  TEXT NOT NULL DEFAULT '/',   -- 虚拟路径前缀，目录级授权
    can_read     INTEGER NOT NULL DEFAULT 1,
    can_write    INTEGER NOT NULL DEFAULT 0,
    created_at   REAL NOT NULL,
    UNIQUE(user_id, vault_id, path_prefix)
);

CREATE TABLE IF NOT EXISTS notes (
    vault_id   TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    ext        TEXT NOT NULL DEFAULT '',
    size       INTEGER NOT NULL DEFAULT 0,
    mtime      REAL NOT NULL DEFAULT 0,
    sha1       TEXT NOT NULL DEFAULT '',
    tags       TEXT NOT NULL DEFAULT '',
    summary    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (vault_id, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_notes_vault ON notes(vault_id);

CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    vault_id UNINDEXED,
    rel_path UNINDEXED,
    title,
    body,
    tags,
    tokenize='trigram'
);

CREATE TABLE IF NOT EXISTS note_meta (
    vault_id   TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    fm_ok      INTEGER NOT NULL DEFAULT 1,
    fm_error   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(vault_id, rel_path)
);

CREATE TABLE IF NOT EXISTS vault_state (
    vault_id       TEXT PRIMARY KEY,
    last_index_at  REAL,
    last_sync_at   REAL,
    last_commit    TEXT NOT NULL DEFAULT '',
    note_count     INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'unindexed'
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,            -- ai_enrich | sync | maintain | index
    vault_id    TEXT NOT NULL DEFAULT '',
    rel_path    TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending|running|done|failed|cancelled
    payload     TEXT NOT NULL DEFAULT '{}',
    result      TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, kind);

CREATE TABLE IF NOT EXISTS maintenance_issues (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id    TEXT NOT NULL,
    rel_path    TEXT NOT NULL DEFAULT '',
    check_name  TEXT NOT NULL,
    severity    TEXT NOT NULL DEFAULT 'info',   -- info|warn|error
    detail      TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    run_id      TEXT NOT NULL DEFAULT '',
    resolved    INTEGER NOT NULL DEFAULT 0,
    UNIQUE(vault_id, rel_path, check_name, detail)
);
CREATE INDEX IF NOT EXISTS idx_issue_vault ON maintenance_issues(vault_id, resolved);

CREATE TABLE IF NOT EXISTS audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    user_id    INTEGER,
    username   TEXT NOT NULL DEFAULT '',
    action     TEXT NOT NULL,
    vault_id   TEXT NOT NULL DEFAULT '',
    rel_path   TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    ip         TEXT NOT NULL DEFAULT '',
    result     TEXT NOT NULL DEFAULT 'ok'
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts DESC);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- AI 编排：写入 / 重新编排必须经过的五节点流程
CREATE TABLE IF NOT EXISTS pipeline_requests (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT NOT NULL,              -- write | create | move | delete | reorganize
    status         TEXT NOT NULL DEFAULT 'running',
                   -- running | auto_approved | waiting_human | approved | rejected | failed | rolled_back
    node           TEXT NOT NULL DEFAULT '',   -- 当前停留在哪个节点：retrieve|analyze|execute|review|human|done
    title          TEXT NOT NULL DEFAULT '',
    vault_id       TEXT NOT NULL DEFAULT '',
    root_path      TEXT NOT NULL DEFAULT '/',
    target_path    TEXT NOT NULL DEFAULT '',
    payload        TEXT NOT NULL DEFAULT '{}', -- 原始请求（内容、来源动作等）
    plan           TEXT NOT NULL DEFAULT '{}', -- 执行产物（diff、备份、moves）
    risk           TEXT NOT NULL DEFAULT 'low',-- low | medium | high
    score          INTEGER NOT NULL DEFAULT 0, -- 审核评分 0-100
    needs_human    INTEGER NOT NULL DEFAULT 0,
    decision       TEXT NOT NULL DEFAULT '',   -- approve | reject | auto
    decision_note  TEXT NOT NULL DEFAULT '',
    decided_by     TEXT NOT NULL DEFAULT '',
    decided_at     REAL,
    actor          TEXT NOT NULL DEFAULT '',
    actor_kind     TEXT NOT NULL DEFAULT '',   -- session | api_key | system
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pipe_status ON pipeline_requests(status, id DESC);

CREATE TABLE IF NOT EXISTS pipeline_steps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  INTEGER NOT NULL REFERENCES pipeline_requests(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL DEFAULT 0,
    node        TEXT NOT NULL,                 -- retrieve|analyze|execute|review|human
    status      TEXT NOT NULL DEFAULT 'done',  -- running | done | skipped | failed | blocked
    output      TEXT NOT NULL DEFAULT '{}',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    started_at  REAL NOT NULL,
    UNIQUE(request_id, node)
);
CREATE INDEX IF NOT EXISTS idx_pipe_step_req ON pipeline_steps(request_id, seq);

CREATE TABLE IF NOT EXISTS pipeline_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL DEFAULT 0,
    node       TEXT NOT NULL DEFAULT '',
    level      TEXT NOT NULL DEFAULT 'info',   -- info | ok | warn | error
    message    TEXT NOT NULL DEFAULT '',
    ts         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pipe_event_ts ON pipeline_events(ts DESC);
"""


class Database:
    """轻量数据库封装：线程内短连接 + WAL，够企业内网单机规模使用。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._local = threading.local()
        with self.conn() as c:
            self._migrate(c)
            c.executescript(SCHEMA)

    # ---------- 迁移 ----------
    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        """把早期 unicode61 分词表迁移为 trigram（中文子串检索）。

        迁移时清空 notes 表，让下一次索引重建（增量也会视为全新）重新灌入。
        """
        try:
            row = c.execute("SELECT sql FROM sqlite_master WHERE name='notes_fts'").fetchone()
        except sqlite3.Error:
            return
        if not row or not row[0]:
            return
        if "unicode61" not in row[0].lower():
            return
        c.execute("DROP TABLE notes_fts")
        try:
            c.execute("DELETE FROM notes")
        except sqlite3.Error:
            pass
        c.commit()

    # ---------- 连接 ----------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self.conn()
        with self._lock:
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    # ---------- 通用 ----------
    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return list(self.conn().execute(sql, tuple(params)).fetchall())

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn().execute(sql, tuple(params)).fetchone()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self.tx() as c:
            cur = c.execute(sql, tuple(params))
            return cur.lastrowid or 0

    # ---------- kv ----------
    def kv_get(self, key: str, default: str = "") -> str:
        row = self.query_one("SELECT value FROM kv WHERE key=?", (key,))
        return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def kv_json(self, key: str, default: Any = None) -> Any:
        raw = self.kv_get(key, "")
        if not raw:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    def kv_set_json(self, key: str, value: Any) -> None:
        self.kv_set(key, json.dumps(value, ensure_ascii=False))

    # ---------- 审计 ----------
    def audit(
        self,
        *,
        action: str,
        username: str = "",
        user_id: int | None = None,
        vault_id: str = "",
        rel_path: str = "",
        detail: str = "",
        ip: str = "",
        result: str = "ok",
    ) -> None:
        self.execute(
            "INSERT INTO audit(ts,user_id,username,action,vault_id,rel_path,detail,ip,result)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (time.time(), user_id, username, action, vault_id, rel_path, detail[:2000], ip, result),
        )
