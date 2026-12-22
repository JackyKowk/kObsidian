"""AI 元数据加工：为笔记生成摘要、标签、别名，可选写回 frontmatter。

Provider
--------
* ``heuristic``（默认，离线可用）：抽取式摘要 + 关键词 / 已有标题结构生成标签。
* ``openai``：任意 OpenAI 兼容 Chat Completions 端点（GPT / Qwen / DeepSeek /
  内部 vLLM 均可），由 ``ai.base_url``、``ai.model``、``ai.api_key_env`` 配置。

任务队列
--------
待处理项落 ``jobs`` 表（kind=ai_enrich），后台 scheduler 按 ``ai.batch_size``
批量消费；也可由 CLI / API 立即执行。写回前需显式开启 ``ai.write_back``。
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .db import Database
from .settings import Settings, VaultConfig
from .vaults import make_summary, parse_frontmatter

STOPWORDS = set(
    """的 了 和 与 及 或 在 是 有 对 为 以 于 上 下 中 我们 你们 他们 这 那 一个 一种
    the a an and or of to in on for with is are be this that it as at by from""".split()
)


@dataclass
class EnrichResult:
    rel_path: str
    summary: str = ""
    tags: list[str] = None  # type: ignore[assignment]
    provider: str = ""
    written: bool = False
    error: str = ""

    def __post_init__(self) -> None:
        if self.tags is None:
            self.tags = []

    def as_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "summary": self.summary,
            "tags": self.tags,
            "provider": self.provider,
            "written": self.written,
            "error": self.error,
        }


class AIEnricher:
    def __init__(self, settings: Settings, db: Database):
        self.s = settings
        self.db = db

    # ------------------------------------------------------------------ #
    @property
    def cfg(self) -> dict:
        return self.s.ai_cfg

    @property
    def provider(self) -> str:
        return (self.cfg.get("provider") or "heuristic").strip().lower()

    def available(self) -> bool:
        if not self.cfg.get("enabled"):
            return False
        if self.provider == "heuristic":
            return True
        return bool(os.environ.get(self.cfg.get("api_key_env", "KOBS_AI_KEY")))

    # ------------------------------------------------------------------ #
    def enqueue(self, vault: VaultConfig, rel_paths: list[str], *, kind: str = "ai_enrich") -> int:
        now = time.time()
        n = 0
        for rel in rel_paths:
            dup = self.db.query_one(
                "SELECT id FROM jobs WHERE kind=? AND vault_id=? AND rel_path=? AND status IN ('pending','running')",
                (kind, vault.id, rel),
            )
            if dup:
                continue
            self.db.execute(
                "INSERT INTO jobs(kind,vault_id,rel_path,status,payload,created_at,updated_at)"
                " VALUES(?,?,?,'pending','{}',?,?)",
                (kind, vault.id, rel, now, now),
            )
            n += 1
        return n

    def enqueue_missing(self, vault: VaultConfig, limit: int = 200) -> int:
        """把所有缺摘要/标签的笔记加入队列。"""
        rows = self.db.query(
            "SELECT rel_path FROM notes WHERE vault_id=? AND (summary='' OR tags='') LIMIT ?",
            (vault.id, limit),
        )
        return self.enqueue(vault, [r["rel_path"] for r in rows])

    def pending_count(self) -> int:
        row = self.db.query_one("SELECT COUNT(*) AS n FROM jobs WHERE kind='ai_enrich' AND status='pending'")
        return row["n"] if row else 0

    # ------------------------------------------------------------------ #
    def process_batch(self, limit: int | None = None) -> list[dict]:
        limit = limit or int(self.cfg.get("batch_size", 5))
        jobs = self.db.query(
            "SELECT * FROM jobs WHERE kind='ai_enrich' AND status='pending' ORDER BY id LIMIT ?", (limit,)
        )
        out: list[dict] = []
        for job in jobs:
            self.db.execute("UPDATE jobs SET status='running', updated_at=? WHERE id=?", (time.time(), job["id"]))
            vault = self.s.vault(job["vault_id"])
            try:
                if not vault:
                    raise RuntimeError("Vault 已从配置移除")
                r = self.enrich_note(vault, job["rel_path"])
                status = "failed" if r.error else "done"
                self.db.execute(
                    "UPDATE jobs SET status=?, result=?, updated_at=? WHERE id=?",
                    (status, json.dumps(r.as_dict(), ensure_ascii=False)[:4000], time.time(), job["id"]),
                )
                out.append(r.as_dict())
            except Exception as exc:  # pragma: no cover
                self.db.execute(
                    "UPDATE jobs SET status='failed', result=?, updated_at=? WHERE id=?",
                    (str(exc)[:500], time.time(), job["id"]),
                )
                out.append({"rel_path": job["rel_path"], "error": str(exc)[:300]})
        return out

    # ------------------------------------------------------------------ #
    def enrich_note(self, vault: VaultConfig, rel_path: str, *, write_back: bool | None = None) -> EnrichResult:
        fs = Path(vault.path) / rel_path.lstrip("/")
        res = EnrichResult(rel_path=rel_path, provider=self.provider)
        try:
            text = fs.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            res.error = f"读取失败: {exc}"
            return res
        meta, body, _, _ = parse_frontmatter(text)
        title = str(meta.get("title") or "") or _first_heading(body) or fs.stem
        content = body[: int(self.cfg.get("max_chars", 6000))]

        if self.provider == "openai" and self.available():
            try:
                data = self._openai_enrich(title, content)
                res.summary = str(data.get("summary") or "")[:300]
                res.tags = [str(t)[:32] for t in (data.get("tags") or [])][:10]
                res.alias = data.get("alias") or []  # type: ignore[attr-defined]
            except Exception as exc:
                res.error = f"AI 调用失败: {exc}"
                return res
        if not res.summary:
            res.summary = self._heuristic_summary(body)
        if not res.tags:
            res.tags = self._heuristic_tags(title, body, meta)

        do_write = self.cfg.get("write_back", False) if write_back is None else write_back
        if do_write:
            try:
                new_text = self._inject_frontmatter(text, meta, res.summary, res.tags)
                if new_text != text:
                    fs.write_text(new_text, encoding="utf-8")
                    res.written = True
                    self._update_index(vault, rel_path, res, body)
            except Exception as exc:
                res.error = f"写回失败: {exc}"
        else:
            self._update_index(vault, rel_path, res, body)
        return res

    # ------------------------------------------------------------------ #
    def _update_index(self, vault: VaultConfig, rel_path: str, res: EnrichResult, body: str) -> None:
        try:
            self.db.execute(
                "UPDATE notes SET summary=?, tags=? WHERE vault_id=? AND rel_path=?",
                (res.summary[:300], " ".join(res.tags), vault.id, rel_path),
            )
        except Exception:
            pass

    @staticmethod
    def _heuristic_summary(body: str) -> str:
        text = re.sub(r"^#{1,6} .*$", "", body, flags=re.M)
        text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
        text = re.sub(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", r"\1", text)
        text = re.sub(r"[>*_`\-]{1,}", " ", text)
        sents = [s.strip() for s in re.split(r"(?<=[。！？.!?])\s*", text) if s.strip()]
        picked = "".join(sents[:2]) if sents else text
        return re.sub(r"\s+", " ", picked).strip()[:200] or make_summary(body)

    @staticmethod
    def _heuristic_tags(title: str, body: str, meta: dict) -> list[str]:
        tags: list[str] = []

        def add(t: str) -> None:
            t = t.strip().lstrip("#")
            if t and t not in tags and len(t) <= 24:
                tags.append(t)

        for m in re.finditer(r"^#{2,3}\s+(.{2,20})$", body, flags=re.M):
            add(m.group(1))
            if len(tags) >= 6:
                break
        words = re.findall(r"[\u4e00-\u9fa5]{2,6}|[A-Za-z][A-Za-z0-9_\-]{2,}", body)
        freq: dict[str, int] = {}
        for w in words:
            lw = w.lower()
            if lw in STOPWORDS or len(w) < 2:
                continue
            freq[w] = freq.get(w, 0) + 1
        for w, _ in sorted(freq.items(), key=lambda kv: -kv[1])[:10]:
            add(w)
            if len(tags) >= 8:
                break
        return tags[:8]

    def _inject_frontmatter(self, text: str, meta: dict, summary: str, tags: list[str]) -> str:
        import yaml

        new_meta = dict(meta or {})
        new_meta.setdefault("summary", summary)
        existing = new_meta.get("tags")
        merged: list[str] = []
        if isinstance(existing, str):
            merged = [x.strip() for x in re.split(r"[,，\s]+", existing) if x.strip()]
        elif isinstance(existing, list):
            merged = [str(x) for x in existing]
        for t in tags:
            if t not in merged:
                merged.append(t)
        new_meta["tags"] = merged
        new_meta.setdefault("kobs_updated", time.strftime("%Y-%m-%d"))

        block = yaml.safe_dump(new_meta, allow_unicode=True, sort_keys=False).strip()
        if text.lstrip().startswith("---"):
            m = re.match(r"\A(---\s*\n.*?\n---\s*\n?)", text, re.S)
            if m:
                return f"---\n{block}\n---\n" + text[m.end() :]
        return f"---\n{block}\n---\n\n{text}"

    # ------------------------------------------------------------------ #
    def _openai_enrich(self, title: str, content: str) -> dict:
        import httpx

        key = os.environ.get(self.cfg.get("api_key_env", "KOBS_AI_KEY"), "")
        base = (self.cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
        model = self.cfg.get("model") or "gpt-4o-mini"
        prompt = (
            "你是知识库管理员。请为下面的笔记输出 JSON："
            '{"summary": "不超过80字的中文摘要", "tags": ["3-6个中文或英文标签"], "alias": ["可选别名"]}。'
            "只输出 JSON，不要解释。\n\n"
            f"标题：{title}\n\n正文：\n{content}"
        )
        with httpx.Client(timeout=45) as client:
            r = client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "你只输出严格 JSON。"},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.2,
                    "response_format": {"type": "json_object"},
                },
            )
            r.raise_for_status()
            content_text = r.json()["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", content_text, re.S)
        return json.loads(m.group(0) if m else content_text)


def _first_heading(body: str) -> str:
    m = re.search(r"^#\s+(.+)$", body, flags=re.M)
    return m.group(1).strip() if m else ""
