"""自动维护：链接健康度、孤儿笔记、重复标题、元数据缺失等检查。

一次运行 = 一个 run_id，结果写入 ``maintenance_issues``；本次未复现的旧问题
会被标记为 resolved，便于观察知识库质量趋势。
"""

from __future__ import annotations

import re
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .db import Database
from .security import fs_to_vpath
from .settings import Settings, VaultConfig
from .vaults import HEADING_RE, parse_note

INDEX_NAMES = {"readme.md", "index.md", "欢迎.md", "home.md", "moc.md"}


@dataclass
class Issue:
    check_name: str
    severity: str
    rel_path: str
    detail: str

    def key(self) -> tuple[str, str, str, str]:
        return (self.rel_path, self.check_name, self.detail[:200], self.severity)


@dataclass
class RunResult:
    vault_id: str
    run_id: str
    issues: list[Issue] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    duration_ms: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "vault_id": self.vault_id,
            "run_id": self.run_id,
            "total": len(self.issues),
            "counts": self.counts,
            "duration_ms": self.duration_ms,
            "errors": self.errors,
        }


class Maintenance:
    def __init__(self, settings: Settings, db: Database):
        self.s = settings
        self.db = db

    # ------------------------------------------------------------------ #
    def run(self, vault: VaultConfig, checks: list[str] | None = None) -> RunResult:
        started = time.time()
        run_id = uuid.uuid4().hex[:12]
        cfg = {**self.s.maintenance_cfg, **(vault.maintenance or {})}
        checks = checks or cfg.get("checks") or []
        stale_days = int(cfg.get("stale_days", 180))
        res = RunResult(vault_id=vault.id, run_id=run_id)
        root = Path(vault.path)
        if not root.exists():
            res.errors.append("Vault 根目录不可访问")
            return res

        notes = self._load_notes(vault)
        if not notes:
            res.errors.append("索引为空，建议先重建索引")
            return res

        by_stem: dict[str, list[str]] = defaultdict(list)
        by_title: dict[str, list[str]] = defaultdict(list)
        for n in notes:
            by_stem[Path(n["rel_path"]).stem.lower()].append(n["rel_path"])
            if n["title"]:
                by_title[n["title"].strip().lower()].append(n["rel_path"])
        all_paths = {n["rel_path"] for n in notes}

        inbound: dict[str, int] = defaultdict(int)
        issues: list[Issue] = []

        for n in notes:
            rel = n["rel_path"]
            ext = Path(rel).suffix.lower()
            body = n.get("body", "")
            meta_ok = bool(n.get("fm_ok", 1))
            fm_error = n.get("fm_error", "")

            if "broken_links" in checks and ext in (".md", ".markdown"):
                for link in self._links(vault, rel, body):
                    target = link.split("#", 1)[0].strip()
                    if not target or re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", target):
                        continue  # 外部链接（http/https/mailto/obsidian:// 等）不参与内部链接校验
                    resolved = self._resolve_link(vault, rel, target, by_stem, all_paths)
                    if resolved is None:
                        issues.append(
                            Issue("broken_links", "warn", rel, f"失效链接 [[{target}]]")
                        )
                    else:
                        inbound[resolved] += 1
            if "empty_notes" in checks and ext in (".md", ".markdown"):
                if len(body.strip()) < 20:
                    issues.append(Issue("empty_notes", "info", rel, "内容近乎为空（<20 字符）"))
            if "untagged" in checks and ext in (".md", ".markdown"):
                if not (n.get("tags") or "").strip():
                    issues.append(Issue("untagged", "info", rel, "缺少标签，不利于检索"))
            if "stale_notes" in checks and n.get("mtime"):
                if (time.time() - float(n["mtime"])) > stale_days * 86400:
                    issues.append(
                        Issue("stale_notes", "info", rel, f"超过 {stale_days} 天未更新")
                    )
            if "missing_frontmatter" in checks and ext in (".md", ".markdown"):
                if not n.get("has_fm"):
                    issues.append(Issue("missing_frontmatter", "info", rel, "缺少 frontmatter（tags/aliases 等）"))
                if not meta_ok:
                    issues.append(Issue("frontmatter_error", "error", rel, fm_error or "frontmatter 解析失败"))

        if "duplicate_titles" in checks:
            for title, paths in by_title.items():
                if len(paths) > 1 and title not in ("", "untitled"):
                    for p in paths:
                        others = ", ".join(x for x in paths if x != p)
                        issues.append(Issue("duplicate_titles", "warn", p, f"标题「{title}」重复：{others}"))

        if "orphan_notes" in checks:
            for n in notes:
                rel = n["rel_path"]
                if Path(rel).name.lower() in INDEX_NAMES or rel.count("/") == 0:
                    continue
                if inbound.get(rel, 0) == 0:
                    issues.append(Issue("orphan_notes", "info", rel, "无任何入链（孤儿笔记）"))

        res.issues = issues
        res.counts = dict(self._counts(issues))
        self._persist(vault.id, run_id, issues)
        res.duration_ms = int((time.time() - started) * 1000)
        return res

    # ------------------------------------------------------------------ #
    def _load_notes(self, vault: VaultConfig) -> list[dict]:
        rows = self.db.query("SELECT * FROM notes WHERE vault_id=?", (vault.id,))
        out: list[dict] = []
        root = Path(vault.path)
        for r in rows:
            d = dict(r)
            ext = Path(d["rel_path"]).suffix.lower()
            d["body"] = ""
            d["has_fm"] = False
            d["fm_ok"] = 1
            d["fm_error"] = ""
            if ext in (".md", ".markdown", ".txt"):
                try:
                    text = (root / d["rel_path"].lstrip("/")).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                d["has_fm"] = text.lstrip().startswith("---")
                parsed = parse_note(text, Path(d["rel_path"]).stem)
                d["body"] = parsed.body
                d["fm_ok"] = 1 if parsed.fm_ok else 0
                d["fm_error"] = parsed.fm_error
            out.append(d)
        return out

    @staticmethod
    def _links(vault: VaultConfig, rel: str, body: str) -> Iterable[str]:
        import re

        for m in re.finditer(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]", body):
            yield m.group(1)
        for m in re.finditer(r"(?<!!)\[[^\]]*\]\(([^)\s]+?)\)", body):
            yield m.group(1)

    @staticmethod
    def _resolve_link(
        vault: VaultConfig,
        from_rel: str,
        target: str,
        by_stem: dict[str, list[str]],
        all_paths: set[str],
    ) -> str | None:
        t = target.strip().replace("\\", "/")
        if t.startswith("/"):
            cand = t
        else:
            base = "/".join(from_rel.split("/")[:-1])
            cand = "/" + (base + "/" + t if base else t)
        cand = cand.replace("//", "/")
        variants = {cand, cand + ".md", cand + ".markdown", cand + ".canvas"}
        for v in variants:
            if v in all_paths:
                return v
        stem = Path(t).stem.lower()
        if stem in by_stem and by_stem[stem]:
            return by_stem[stem][0]
        return None

    @staticmethod
    def _counts(issues: list[Issue]) -> dict[str, int]:
        c: dict[str, int] = defaultdict(int)
        for i in issues:
            c[i.check_name] += 1
        return dict(c)

    def _persist(self, vault_id: str, run_id: str, issues: list[Issue]) -> None:
        now = time.time()
        seen_keys = {i.key() for i in issues}
        with self.db.tx() as c:
            old = c.execute(
                "SELECT id,rel_path,check_name,detail,severity FROM maintenance_issues"
                " WHERE vault_id=? AND resolved=0",
                (vault_id,),
            ).fetchall()
            for row in old:
                k = (row["rel_path"], row["check_name"], (row["detail"] or "")[:200], row["severity"])
                if k not in seen_keys:
                    c.execute("UPDATE maintenance_issues SET resolved=1 WHERE id=?", (row["id"],))
            for i in issues:
                c.execute(
                    "INSERT INTO maintenance_issues(vault_id,rel_path,check_name,severity,detail,created_at,run_id,resolved)"
                    " VALUES(?,?,?,?,?,?,?,0)"
                    " ON CONFLICT(vault_id,rel_path,check_name,detail) DO UPDATE SET"
                    " severity=excluded.severity, created_at=excluded.created_at, run_id=excluded.run_id, resolved=0",
                    (vault_id, i.rel_path, i.check_name, i.severity, i.detail[:200], now, run_id),
                )
        self.db.kv_set_json(
            f"maintenance.last.{vault_id}",
            {"run_id": run_id, "at": now, "counts": self._counts(issues), "total": len(issues)},
        )

    # ------------------------------------------------------------------ #
    def issues(
        self,
        vault_id: str = "",
        *,
        check_name: str = "",
        unresolved_only: bool = True,
        limit: int = 200,
    ) -> list[dict]:
        sql = "SELECT * FROM maintenance_issues WHERE 1=1"
        params: list[Any] = []
        if vault_id:
            sql += " AND vault_id=?"
            params.append(vault_id)
        if check_name:
            sql += " AND check_name=?"
            params.append(check_name)
        if unresolved_only:
            sql += " AND resolved=0"
        sql += " ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, rel_path LIMIT ?"
        params.append(limit)
        return [dict(r) for r in self.db.query(sql, params)]

    def summary(self, vault_id: str = "") -> dict:
        sql = (
            "SELECT check_name, severity, COUNT(*) AS n FROM maintenance_issues"
            " WHERE resolved=0" + (" AND vault_id=?" if vault_id else "") + " GROUP BY check_name, severity"
        )
        rows = self.db.query(sql, (vault_id,) if vault_id else ())
        by_check: dict[str, int] = defaultdict(int)
        by_sev: dict[str, int] = defaultdict(int)
        for r in rows:
            by_check[r["check_name"]] += r["n"]
            by_sev[r["severity"]] += r["n"]
        return {"by_check": dict(by_check), "by_severity": dict(by_sev), "total": sum(by_check.values())}
