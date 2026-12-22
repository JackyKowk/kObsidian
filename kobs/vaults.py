"""Vault 扫描、Frontmatter 解析、全文索引与目录树。

索引策略：以 ``(vault_id, rel_path)`` 为主键做**增量同步**——只重解析 mtime/size
变化的文件；FTS5 表与 ``notes`` 表在同一事务内更新。
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import yaml

from .db import Database
from .security import fs_to_vpath, norm_vpath
from .settings import Settings, VaultConfig

# --------------------------------------------------------------------------- #
# Frontmatter
# --------------------------------------------------------------------------- #
FM_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.S)
HEADING_RE = re.compile(r"^#\s+(.+)$", re.M)
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
MDLINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+?)\)")
TAG_INLINE_RE = re.compile(r"(?<!\w)#([\w\u4e00-\u9fa5/\-]+)")


@dataclass
class ParsedNote:
    meta: dict[str, Any] = None  # type: ignore[assignment]
    body: str = ""
    tags: list[str] = None  # type: ignore[assignment]
    title: str = ""
    links: list[str] = None  # type: ignore[assignment]
    fm_ok: bool = True
    fm_error: str = ""

    def __post_init__(self) -> None:
        if self.meta is None:
            self.meta = {}
        if self.tags is None:
            self.tags = []
        if self.links is None:
            self.links = []


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str, bool, str]:
    m = FM_RE.match(text)
    if not m:
        return {}, text, True, ""
    raw = m.group(1)
    body = text[m.end() :]
    try:
        data = yaml.safe_load(raw) or {}
        if not isinstance(data, dict):
            return {}, text, False, "frontmatter 不是键值结构"
        return data, body, True, ""
    except yaml.YAMLError as exc:
        return {}, text, False, f"YAML 解析失败: {exc.__class__.__name__}"


def _norm_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,，\s]+", value)
    elif isinstance(value, (list, tuple, set)):
        parts = [str(x) for x in value]
    else:
        parts = [str(value)]
    out: list[str] = []
    for t in parts:
        t = str(t).strip().lstrip("#").strip()
        if t and t not in out:
            out.append(t[:64])
    return out


def _strip_code_blocks(text: str) -> str:
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    return re.sub(r"`[^`\n]*`", "", text)


def parse_note(text: str, fallback_title: str) -> ParsedNote:
    meta, body, ok, err = parse_frontmatter(text)
    note = ParsedNote(meta=meta, body=body, fm_ok=ok, fm_error=err)
    tags = _norm_tags(meta.get("tags") or meta.get("tag"))
    for t in TAG_INLINE_RE.findall(_strip_code_blocks(body)):
        if t not in tags:
            tags.append(t)
    note.tags = tags[:64]
    title = meta.get("title") or meta.get("name")
    if not title:
        h = HEADING_RE.search(body)
        title = h.group(1).strip() if h else fallback_title
    note.title = str(title).strip()[:200]
    clean = _strip_code_blocks(body)
    links = [x.strip() for x in WIKILINK_RE.findall(clean)]
    links += [x for x in MDLINK_RE.findall(clean) if not re.match(r"^[a-z]+://", x)]
    seen: list[str] = []
    for link in links:
        if link not in seen:
            seen.append(link)
    note.links = seen
    return note


def make_summary(body: str, limit: int = 160) -> str:
    text = re.sub(r"^#+ .*$", "", body, flags=re.M)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", r"\1", text)
    text = re.sub(r"[*_`>#\-]{1,}", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #
@dataclass
class ScanResult:
    vault_id: str
    added: int = 0
    updated: int = 0
    removed: int = 0
    skipped: int = 0
    total: int = 0
    errors: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []

    def as_dict(self) -> dict[str, Any]:
        return {
            "vault_id": self.vault_id,
            "added": self.added,
            "updated": self.updated,
            "removed": self.removed,
            "skipped": self.skipped,
            "total": self.total,
            "errors": self.errors[:20],
        }


def iter_vault_files(vault: VaultConfig, cfg: dict) -> Iterable[Path]:
    root = vault.path
    if not root.exists():
        return
    exts = {e.lower() for e in cfg.get("include_ext") or [".md"]}
    exclude = {d.lower() for d in cfg.get("exclude_dirs") or []}
    max_bytes = int(cfg.get("max_file_bytes") or 2_000_000)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d.lower() not in exclude and not d.startswith(".")]
        for name in filenames:
            p = Path(dirpath) / name
            if p.suffix.lower() not in exts:
                continue
            try:
                if p.stat().st_size > max_bytes:
                    continue
            except OSError:
                continue
            yield p


class VaultIndex:
    """Vault 索引器。"""

    def __init__(self, settings: Settings, db: Database):
        self.s = settings
        self.db = db

    # ---- 索引 ----
    def reindex(self, vault: VaultConfig, *, full: bool = False) -> ScanResult:
        res = ScanResult(vault.id)
        if not vault.path.exists():
            res.errors.append("Vault 根目录不存在或不可访问")
            self._touch_state(vault.id, status="missing", note_count=0)
            return res

        existing = {
            r["rel_path"]: r
            for r in self.db.query("SELECT rel_path, mtime, size, sha1 FROM notes WHERE vault_id=?", (vault.id,))
        }
        seen: set[str] = set()
        rows: list[tuple] = []

        for fs_path in iter_vault_files(vault, self.s.index_cfg):
            try:
                rel = fs_to_vpath(vault.path, fs_path)
                st = fs_path.stat()
            except (OSError, ValueError):
                res.skipped += 1
                continue
            seen.add(rel)
            prev = existing.get(rel)
            if (
                not full
                and prev is not None
                and abs(prev["mtime"] - st.st_mtime) < 0.001
                and int(prev["size"]) == st.st_size
            ):
                res.skipped += 1
                continue
            try:
                raw = fs_path.read_bytes()
            except OSError as exc:
                res.errors.append(f"{rel}: 读取失败 {exc}")
                continue
            sha1 = hashlib.sha1(raw).hexdigest()
            is_md = fs_path.suffix.lower() in (".md", ".markdown")
            fm_ok, fm_err = True, ""
            if fs_path.suffix.lower() in (".md", ".markdown", ".txt"):
                text = raw.decode("utf-8", errors="replace")
                note = parse_note(text, fs_path.stem)
                body_index = note.body[:200_000]
                title = note.title
                tags = " ".join(note.tags)
                summary = make_summary(note.body)
                if is_md:
                    fm_ok, fm_err = note.fm_ok, note.fm_error
            else:  # canvas 等：只索引文件名
                title = fs_path.stem
                tags = ""
                summary = ""
                body_index = ""
            if prev is not None:
                res.updated += 1
            else:
                res.added += 1
            rows.append(
                (
                    vault.id,
                    rel,
                    title,
                    fs_path.suffix.lower(),
                    st.st_size,
                    st.st_mtime,
                    sha1,
                    tags,
                    summary,
                    body_index,
                    fm_ok,
                    fm_err,
                )
            )

        removed = [p for p in existing if p not in seen]
        res.removed = len(removed)
        res.total = len(seen)

        with self.db.tx() as c:
            if full:
                c.execute("DELETE FROM notes WHERE vault_id=?", (vault.id,))
                c.execute("DELETE FROM notes_fts WHERE vault_id=?", (vault.id,))
            for p in removed:
                c.execute("DELETE FROM notes WHERE vault_id=? AND rel_path=?", (vault.id, p))
                c.execute("DELETE FROM notes_fts WHERE vault_id=? AND rel_path=?", (vault.id, p))
            for row in rows:
                (vid, rel, title, ext, size, mtime, sha1, tags, summary, body, fm_ok, fm_err) = row
                c.execute(
                    "INSERT INTO notes(vault_id,rel_path,title,ext,size,mtime,sha1,tags,summary)"
                    " VALUES(?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(vault_id,rel_path) DO UPDATE SET"
                    " title=excluded.title, ext=excluded.ext, size=excluded.size,"
                    " mtime=excluded.mtime, sha1=excluded.sha1, tags=excluded.tags,"
                    " summary=excluded.summary",
                    (vid, rel, title, ext, size, mtime, sha1, tags, summary),
                )
                c.execute("DELETE FROM notes_fts WHERE vault_id=? AND rel_path=?", (vid, rel))
                c.execute(
                    "INSERT INTO notes_fts(vault_id,rel_path,title,body,tags) VALUES(?,?,?,?,?)",
                    (vid, rel, title, body, tags),
                )
                c.execute(
                    "INSERT INTO note_meta(vault_id,rel_path,fm_ok,fm_error) VALUES(?,?,?,?)"
                    " ON CONFLICT(vault_id,rel_path) DO UPDATE SET"
                    " fm_ok=excluded.fm_ok, fm_error=excluded.fm_error",
                    (vid, rel, 1 if fm_ok else 0, fm_err),
                )
        self._touch_state(vault.id, status="ok", note_count=res.total)
        return res

    def _touch_state(self, vault_id: str, *, status: str, note_count: int) -> None:
        now = time.time()
        self.db.execute(
            "INSERT INTO vault_state(vault_id,last_index_at,note_count,status) VALUES(?,?,?,?)"
            " ON CONFLICT(vault_id) DO UPDATE SET last_index_at=excluded.last_index_at,"
            " note_count=excluded.note_count, status=excluded.status",
            (vault_id, now, note_count, status),
        )

    # ---- 查询 ----
    def note_row(self, vault_id: str, rel_path: str) -> dict | None:
        row = self.db.query_one("SELECT * FROM notes WHERE vault_id=? AND rel_path=?", (vault_id, rel_path))
        return dict(row) if row else None

    def state(self, vault_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM vault_state WHERE vault_id=?", (vault_id,))
        return dict(row) if row else {}

    def search(
        self,
        query: str,
        *,
        vault_ids: list[str],
        allowed_prefixes: list[tuple[str, str]] | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """全文搜索。``allowed_prefixes`` 为 [(vault_id, vpath_prefix)] 的授权范围。

        策略：trigram 分词支持中英文子串检索（要求检索串 >= 3 字符），
        短查询（如两个汉字的关键词）走 LIKE 兜底扫描，保证可命中。
        """
        q = (query or "").strip()
        if not q:
            return []
        terms = [t for t in re.split(r"\s+", q) if t]
        compact = q.replace(" ", "")
        rows: list[Any] = []
        if len(compact) >= 3 and terms:
            match = " ".join('"' + t.replace('"', "") + '"' for t in terms)
            try:
                rows = self.db.query(
                    "SELECT vault_id, rel_path, title,"
                    " snippet(notes_fts, 3, '[', ']', '…', 12) AS snip,"
                    " bm25(notes_fts) AS score"
                    " FROM notes_fts WHERE notes_fts MATCH ? ORDER BY score LIMIT ?",
                    (match, max(limit * 5, 50)),
                )
            except Exception:
                rows = []
        if not rows:
            like = f"%{q}%"
            rows = self.db.query(
                "SELECT vault_id, rel_path, title,"
                " substr(body, max(instr(body, ?) - 40, 1), 200) AS snip, 0 AS score"
                " FROM notes_fts WHERE body LIKE ? OR title LIKE ? OR tags LIKE ? LIMIT ?",
                (q, like, like, like, max(limit * 5, 50)),
            )
        out: list[dict] = []
        for r in rows:
            vid = r["vault_id"]
            if vault_ids and vid not in vault_ids:
                continue
            if allowed_prefixes is not None and not any(
                vid == pv and (pp == "/" or r["rel_path"] == pp or r["rel_path"].startswith(pp + "/"))
                for pv, pp in allowed_prefixes
            ):
                continue
            out.append(
                {
                    "vault_id": vid,
                    "path": r["rel_path"],
                    "title": r["title"],
                    "snippet": (r["snip"] or "")[:400],
                    "score": round(float(r["score"] or 0), 4),
                }
            )
            if len(out) >= limit:
                break
        return out


def note_meta_table_ddl() -> str:
    return (
        "CREATE TABLE IF NOT EXISTS note_meta ("
        "vault_id TEXT NOT NULL, rel_path TEXT NOT NULL,"
        "fm_ok INTEGER NOT NULL DEFAULT 1, fm_error TEXT NOT NULL DEFAULT '',"
        "PRIMARY KEY(vault_id, rel_path))"
    )
