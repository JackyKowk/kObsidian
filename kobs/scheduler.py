"""后台守护：定时索引 / Git 同步 / 维护巡检 / AI 队列消费。

以线程方式运行在 API 进程内（可用 ``KOBS_NO_SCHEDULER=1`` 关闭），
也支持 ``python -m kobs.cli daemon`` 以独立进程运行。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .ai_enrich import AIEnricher
from .agent_api import EventBus
from .db import Database
from .git_sync import GitSync
from .maintenance import Maintenance
from .service import Service
from .settings import Settings, VaultConfig
from .vaults import VaultIndex

log = logging.getLogger("kobs.scheduler")


@dataclass
class TaskState:
    name: str
    interval: int
    last_run: float = 0.0
    last_result: dict = field(default_factory=dict)
    runs: int = 0
    errors: int = 0


class Scheduler:
    def __init__(self, settings: Settings, db: Database, service: Service, events: EventBus | None = None):
        self.s = settings
        self.db = db
        self.svc = service
        self.index = VaultIndex(settings, db)
        self.git = GitSync(settings)
        self.maint = Maintenance(settings, db)
        self.ai = AIEnricher(settings, db)
        self.events = events
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tasks: dict[str, TaskState] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    def register_defaults(self) -> None:
        git_cfg = self.s.git_cfg
        m_cfg = self.s.maintenance_cfg
        ai_cfg = self.s.ai_cfg
        if git_cfg.get("enabled"):
            self.add_task("git_sync", int(git_cfg.get("interval_minutes", 15)) * 60, self._job_git_sync)
        if m_cfg.get("enabled"):
            self.add_task("maintenance", int(m_cfg.get("interval_minutes", 60)) * 60, self._job_maintenance)
        if ai_cfg.get("enabled"):
            self.add_task("ai_enrich", int(ai_cfg.get("interval_minutes", 30)) * 60, self._job_ai)
        self.add_task("index_watch", 300, self._job_index_watch)
        self.add_task("git_status", 60, self._job_git_status, run_immediately=True)

    def add_task(self, name: str, interval: int, fn: Callable[[], dict], *, run_immediately: bool = False) -> None:
        st = TaskState(name=name, interval=max(15, interval))
        if run_immediately:
            st.last_run = 0.0
        else:
            st.last_run = time.time()  # 启动后先等一个周期
        self._tasks[name] = st
        setattr(self, f"_fn_{name}", fn)

    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if os.environ.get("KOBS_NO_SCHEDULER") == "1":
            log.info("调度器已按环境变量禁用")
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="kobs-scheduler", daemon=True)
        self._thread.start()
        log.info("后台守护启动，任务：%s", ", ".join(self._tasks))

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            for name, st in list(self._tasks.items()):
                if now - st.last_run < st.interval:
                    continue
                fn = getattr(self, f"_fn_{name}", None)
                if not fn:
                    continue
                st.last_run = now
                try:
                    result = fn() or {}
                    st.last_result = result
                    st.runs += 1
                except Exception as exc:  # pragma: no cover
                    st.errors += 1
                    st.last_result = {"error": str(exc)[:300]}
                    log.exception("任务 %s 失败", name)
            self._stop.wait(5)

    def status(self) -> dict:
        now = time.time()
        out = []
        for name, st in self._tasks.items():
            out.append(
                {
                    "name": name,
                    "interval_seconds": st.interval,
                    "runs": st.runs,
                    "errors": st.errors,
                    "last_run": st.last_run,
                    "next_in": max(0, int(st.last_run + st.interval - now)),
                    "last_result": st.last_result,
                }
            )
        return {"running": bool(self._thread and self._thread.is_alive()), "tasks": out}

    # ------------------------------------------------------------------ #
    # 具体作业
    # ------------------------------------------------------------------ #
    def _job_git_sync(self) -> dict:
        cfg = self.s.git_cfg
        out: dict = {"vaults": []}
        for v in self.s.vaults():
            if not v.enabled:
                continue
            vcfg = {**cfg, **(v.git or {})}
            if not vcfg.get("auto_commit") and not vcfg.get("auto_pull"):
                continue
            rep = self.git.sync(
                v,
                commit=bool(vcfg.get("auto_commit")),
                pull=bool(vcfg.get("auto_pull")),
                push=bool(vcfg.get("auto_push")),
            )
            self._record_sync(v, rep)
            out["vaults"].append(rep.as_dict())
            if self.events and (rep.committed or rep.pulled):
                self.events.emit(
                    "vault.synced",
                    {"vault_id": v.id, **rep.as_dict()},
                    actor="scheduler",
                    vault_id=v.id,
                )
        return out

    def _record_sync(self, v: VaultConfig, rep) -> None:
        self.db.execute(
            "INSERT INTO vault_state(vault_id,last_sync_at,last_commit,note_count,status)"
            " VALUES(?,?,?,COALESCE((SELECT note_count FROM vault_state WHERE vault_id=?),0),'ok')"
            " ON CONFLICT(vault_id) DO UPDATE SET last_sync_at=excluded.last_sync_at,"
            " last_commit=COALESCE(NULLIF(excluded.last_commit,''),vault_state.last_commit)",
            (v.id, time.time(), rep.commit_id or "", v.id),
        )

    def _job_git_status(self) -> dict:
        out = []
        for v in self.s.vaults():
            if v.enabled:
                info = self.git.info(v)
                out.append(info)
        return {"vaults": out}

    def _job_maintenance(self) -> dict:
        out = {"vaults": []}
        for v in self.s.vaults():
            if not v.enabled:
                continue
            vcfg = {**self.s.maintenance_cfg, **(v.maintenance or {})}
            if not vcfg.get("enabled", True):
                continue
            res = self.maint.run(v)
            out["vaults"].append(res.as_dict())
            if self.events and res.counts.get("broken_links"):
                self.events.emit(
                    "maintenance.alert",
                    res.as_dict(),
                    actor="scheduler",
                    vault_id=v.id,
                )
        return out

    def _job_ai(self) -> dict:
        if not self.ai.available():
            return {"skipped": "AI 未启用或缺少密钥"}
        n = self.ai.pending_count()
        if n == 0:
            for v in self.s.vaults():
                if v.enabled:
                    self.ai.enqueue_missing(v, limit=50)
        results = self.ai.process_batch()
        return {"processed": len(results), "pending": self.ai.pending_count()}

    def _job_index_watch(self) -> dict:
        out = {"vaults": []}
        for v in self.s.vaults():
            if not v.enabled:
                continue
            res = self.index.reindex(v)
            if res.added or res.updated or res.removed:
                out["vaults"].append(res.as_dict())
                if self.events and (res.added or res.updated):
                    self.events.emit("vault.indexed", res.as_dict(), actor="scheduler", vault_id=v.id)
        return out
