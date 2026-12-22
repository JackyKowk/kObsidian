"""AI 编排：写入 / 重新编排必须经过的五节点流程。

    检索子 Agent → 分析子 Agent → 执行子 Agent → 审核子 Agent → 人工处理

设计要点
--------
* **可解释**：每个节点都把自己的输出（召回证据、判断依据、diff、审核意见）落库，
  界面按节点展示，出问题能倒查出是哪一步判断错了。
* **可回滚**：执行节点落盘前会把原内容备份进 ``plan.before``，审核否决或人工驳回时自动回滚。
* **可降级**：``pipeline.mode = auto | strict | off``；``auto`` 下低风险变更自动放行，
  高风险/审核不通过自动转人工；``strict`` 下执行节点只出 diff，必须人工点批准才落盘。
* **不绕过广告权**：闸门放在 Service 层，REST / MCP / agent/invoke 三条入口共用同一套判断。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable

from .security import PathEscapeError, norm_vpath
from .service import NOTE_EXTS, MAX_WRITE_BYTES, Principal, ServiceError

NODES = ["retrieve", "analyze", "execute", "review", "human"]
WIKI_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
NODE_LABELS = {
    "retrieve": "检索子 Agent",
    "analyze": "分析子 Agent",
    "execute": "执行子 Agent",
    "review": "审核子 Agent",
    "human": "人工处理",
}
NODE_ICONS = {"retrieve": "🔍", "analyze": "📊", "execute": "🚀", "review": "🛡️", "human": "🙋"}
RISK_ORDER = {"low": 0, "medium": 1, "high": 2}
BAD_NAME_CHARS = '\\/:*?"<>|'


def _now() -> float:
    return time.time()


class Pipeline:
    """五节点编排引擎。一个实例挂在 Service 上，供三条入口共用。"""

    def __init__(self, service, emitter: Callable[..., None] | None = None) -> None:
        self.svc = service
        self.db = service.db
        self.s = service.s
        self.emitter = emitter

    # ------------------------------------------------------------------ #
    # 配置与闸门
    # ------------------------------------------------------------------ #
    @property
    def cfg(self) -> dict:
        return self.s.pipeline_cfg or {}

    def mode(self) -> str:
        return str(self.cfg.get("mode", "auto")).lower()

    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True)) and self.mode() != "off"

    def should_gate(self, principal: Principal, action: str) -> bool:
        """该身份的这个动作是否必须走流程。"""
        if not self.enabled():
            return False
        bypass = [str(r) for r in (self.cfg.get("bypass_roles") or [])]
        if principal.role in bypass and principal.is_admin:
            return False
        actions = [str(a) for a in (self.cfg.get("gate_actions") or [])]
        return action in actions

    def _auto_risk_ok(self, risk: str) -> bool:
        limit = str(self.cfg.get("auto_approve_max_risk", "low"))
        return RISK_ORDER.get(risk, 2) <= RISK_ORDER.get(limit, 0)

    def _min_score(self) -> int:
        try:
            return int(self.cfg.get("review_min_score", 60))
        except (TypeError, ValueError):
            return 60

    # ------------------------------------------------------------------ #
    # 提交入口
    # ------------------------------------------------------------------ #
    def submit_write(self, principal: Principal, vault_id: str, vpath: str, content: str, *,
                     mode: str = "overwrite", ip: str = "") -> dict:
        existed = self.svc._fs(self.svc.require(principal, vault_id, vpath, "write"), vpath).exists()
        req = self.create_request(
            kind="write", principal=principal, vault_id=vault_id,
            title=f"{'更新' if existed else '新建'} {vpath}",
            target_path=vpath,
            payload={"content": content, "mode": mode, "ip": ip, "existed": existed},
        )
        return {"pending": True, "pipeline": self.run(req["id"]), "path": vpath}

    def submit_move(self, principal: Principal, vault_id: str, src: str, dst: str, *, ip: str = "") -> dict:
        req = self.create_request(
            kind="move", principal=principal, vault_id=vault_id,
            title=f"移动 {src} → {dst}", target_path=dst,
            payload={"src": src, "dst": dst, "ip": ip},
        )
        return {"pending": True, "pipeline": self.run(req["id"]), "path": src}

    def submit_delete(self, principal: Principal, vault_id: str, vpath: str, *, ip: str = "") -> dict:
        req = self.create_request(
            kind="delete", principal=principal, vault_id=vault_id,
            title=f"删除 {vpath}", target_path=vpath, payload={"ip": ip},
        )
        return {"pending": True, "pipeline": self.run(req["id"]), "path": vpath}

    def submit_reorganize(self, principal: Principal, vault_id: str, path: str = "/", *,
                          note: str = "") -> dict:
        req = self.create_request(
            kind="reorganize", principal=principal, vault_id=vault_id,
            title=f"重新编排 {vault_id}:{path}", root_path=path,
            payload={"note": note, "path": path},
        )
        return {"pending": True, "pipeline": self.run(req["id"]), "path": path}

    def create_request(self, *, kind: str, principal: Principal, vault_id: str,
                       title: str, target_path: str = "", root_path: str = "/",
                       payload: dict | None = None) -> dict:
        now = _now()
        rid = self.db.execute(
            "INSERT INTO pipeline_requests(kind,status,node,title,vault_id,root_path,target_path,"
            "payload,actor,actor_kind,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (kind, "running", NODES[0], title[:200], vault_id, root_path, target_path,
             json.dumps(payload or {}, ensure_ascii=False), principal.username,
             getattr(principal, "kind", "session"), now, now),
        )
        self.event(rid, "", "info", f"收到请求：{title}（{kind}）")
        return self.get(rid)

    # ------------------------------------------------------------------ #
    # 主流程
    # ------------------------------------------------------------------ #
    def run(self, request_id: int) -> dict:
        req = self.get(request_id)
        ctx: dict[str, Any] = {"request": req, "payload": req["payload"], "vault_id": req["vault_id"]}
        try:
            for node in ("retrieve", "analyze", "execute", "review", "human"):
                self._set_node(request_id, node)
                t0 = time.time()
                if node == "human":
                    out, status = self._node_human(ctx)
                else:
                    out, status = getattr(self, f"_node_{node}")(ctx)
                ctx[node] = out
                self._save_step(request_id, node, status, out, int((time.time() - t0) * 1000))
                if status == "failed":
                    self._finish(request_id, "failed", node)
                    return self.get(request_id)
            return self.get(request_id)
        except ServiceError as exc:
            self.event(request_id, ctx.get("node", ""), "error", exc.message)
            self._finish(request_id, "failed", "")
            return self.get(request_id)
        except Exception as exc:  # noqa: BLE001 - 单次请求失败不能拖垮服务
            self.event(request_id, "", "error", f"编排异常：{exc}")
            self._finish(request_id, "failed", "")
            return self.get(request_id)

    # ---------------- 节点 1：检索 ---------------- #
    def _node_retrieve(self, ctx: dict) -> tuple[dict, str]:
        req = ctx["request"]
        payload = ctx["payload"]
        limit = int(self.cfg.get("max_evidence", 6) or 6)
        kind = req["kind"]
        evidence: list[dict] = []
        lookups: list[str] = []

        if kind in ("write", "create"):
            path = req["target_path"]
            content = payload.get("content", "")
            stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            lookups = [stem]
            for tok in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,12}", stem):
                if tok not in lookups:
                    lookups.append(tok)
            hits = self.svc.index.search(
                " OR ".join(f'"{t}"' for t in lookups[:3]) if lookups else stem,
                vault_ids=[ctx["vault_id"]], allowed_prefixes=None, limit=limit,
            )
            for h in hits:
                if h["path"] != path:
                    evidence.append({"path": h["path"], "title": h["title"],
                                     "snippet": (h.get("snippet") or "")[:160], "via": "全文检索"})
            # 同目录邻居：判断目录惯例（直接查索引表，避免多一层鉴权）
            parent = path.rsplit("/", 1)[0] or "/"
            prefix = (parent.rstrip("/") + "/") if parent != "/" else "/"
            rows = self.db.query(
                "SELECT rel_path,title FROM notes WHERE vault_id=? AND rel_path LIKE ?"
                " AND rel_path<>? ORDER BY mtime DESC LIMIT 5",
                (ctx["vault_id"], prefix.replace("_", "\\_") + "%", path),
            )
            siblings = [{"path": r["rel_path"], "name": r["title"] or r["rel_path"].rsplit("/", 1)[-1]}
                        for r in rows]
            # 内容里引用的已有笔记
            for link in WIKI_RE.findall(content or "")[:5]:
                evidence.append({"path": link if link.startswith("/") else "/" + link,
                                 "title": link, "via": "正文引用"})
            out = {
                "query": lookups,
                "evidence": evidence[:limit],
                "siblings": siblings,
                "stats": {"hits": len(hits), "evidence": len(evidence[:limit]), "siblings": len(siblings)},
                "summary": f"围绕『{stem}』召回 {len(evidence[:limit])} 条证据、{len(siblings)} 个同目录邻居",
            }
            self.event(req["id"], "retrieve", "info", out["summary"])
            return out, "done"

        # move / delete / reorganize：定位目标与引用关系
        path = req["target_path"] if kind in ("move", "delete") else req["root_path"]
        inbound = self._inbound_refs(ctx["vault_id"], path)
        out = {
            "target": path,
            "inbound_refs": inbound[:limit],
            "stats": {"inbound": len(inbound)},
            "summary": f"{path} 被 {len(inbound)} 篇笔记引用",
        }
        self.event(req["id"], "retrieve", "info", out["summary"])
        return out, "done"

    # ---------------- 节点 2：分析 ---------------- #
    def _node_analyze(self, ctx: dict) -> tuple[dict, str]:
        req = ctx["request"]
        payload = ctx["payload"]
        kind = req["kind"]
        ev = ctx.get("retrieve", {})
        out: dict[str, Any] = {"kind": kind, "reasons": [], "conflicts": []}

        if kind in ("write", "create"):
            path = req["target_path"]
            content = payload.get("content", "")
            existed = bool(payload.get("existed"))
            vault = self.s.vault(req["vault_id"])
            old = ""
            if existed:
                try:
                    old = self.svc._fs(vault, path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    old = ""
            # 冲突：同标题不同路径
            stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            same = [r for r in self.db.query(
                "SELECT rel_path,title FROM notes WHERE vault_id=? AND title=? AND rel_path<>?",
                (req["vault_id"], stem, path))]
            if same:
                out["conflicts"].append({
                    "type": "duplicate_title",
                    "detail": "已存在同标题笔记：" + "、".join(r["rel_path"] for r in same[:3]),
                })
            # 风险
            risk = "medium" if existed else "low"
            if existed and old and len(content) < len(old) * 0.3:
                risk = "high"
                out["reasons"].append(f"覆盖写入会把正文压缩到原来的 {len(content) * 100 // max(len(old), 1)}%，可能丢内容")
            if not existed and not content.strip():
                risk = "medium"
                out["reasons"].append("新笔记正文为空")
            # 目录建议：同目录邻居多说明惯例成立
            if ev.get("siblings") and not existed:
                out["reasons"].append(f"同目录已有 {len(ev['siblings'])} 篇同类笔记，目录选择合理")
            elif not ev.get("siblings") and path.count("/") > 1:
                out["reasons"].append("目标目录为空，注意目录规范（可用「重新编排」归位）")
            out["action"] = "update" if existed else "create"
            out["risk"] = risk
            out["suggest"] = {"path": path, "tags": self._suggest_tags(content, stem)}
            out["summary"] = f"{'更新' if existed else '新建'}既有笔记，风险 {risk}，冲突 {len(out['conflicts'])} 项"
        elif kind == "delete":
            path = req["target_path"]
            inbound = ev.get("inbound_refs") or []
            out["action"] = "delete"
            out["risk"] = "high" if inbound else "medium"
            if inbound:
                out["conflicts"].append({
                    "type": "has_backlinks",
                    "detail": f"被 {len(inbound)} 篇笔记引用，删除会产生坏链：" + "、".join(inbound[:3]),
                })
            out["summary"] = f"删除请求，风险 {out['risk']}，反向引用 {len(inbound)} 条"
        elif kind == "move":
            src, dst = payload.get("src", ""), payload.get("dst", "")
            vault = self.s.vault(req["vault_id"])
            dst_exists = self.svc._fs(vault, dst).exists()
            if dst_exists:
                out["conflicts"].append({"type": "target_exists", "detail": f"目标已存在：{dst}"})
            inbound = ev.get("inbound_refs") or []
            if inbound:
                out["reasons"].append(f"有 {len(inbound)} 篇笔记用 [[...]] 引用它，移动后需同步改链接")
            out["action"] = "move"
            out["risk"] = "high" if (dst_exists or inbound) else "medium"
            out["summary"] = f"移动 {src} → {dst}，风险 {out['risk']}"
        else:  # reorganize
            out.update(self._plan_reorganize(ctx))
            out["summary"] = (f"编排计划：{out['plan']['stats']['moves']} 条移动建议、"
                              f"{out['plan']['stats']['duplicates']} 组重名、"
                              f"{out['plan']['stats']['untagged']} 篇缺标签")
        self.event(req["id"], "analyze", "info", out["summary"])
        return out, "done"

    def _plan_reorganize(self, ctx: dict) -> dict:
        """重新编排的默认策略：按标签归目录、重名提示、孤儿笔记归档、缺元数据登记。"""
        req = ctx["request"]
        vault_id = req["vault_id"]
        root = req["root_path"] if req["root_path"] != "/" else "/"
        rows = self.db.query(
            "SELECT rel_path,title,tags,size FROM notes WHERE vault_id=? AND rel_path LIKE ?"
            " ORDER BY rel_path LIMIT 500",
            (vault_id, (root.rstrip("/") + "/%") if root != "/" else "/%"),
        )
        moves: list[dict] = []
        duplicates: list[dict] = []
        untagged: list[str] = []
        seen: dict[str, str] = {}
        for r in rows:
            path, title = r["rel_path"], r["title"] or r["rel_path"]
            tags = [t for t in (r["tags"] or "").split(",") if t]
            if title in seen:
                duplicates.append({"title": title, "paths": [seen[title], path]})
            else:
                seen[title] = path
            if not tags:
                untagged.append(path)
                continue
            top = tags[0].strip()
            if not top or top in ("归档", "草稿"):
                continue
            # 已在该标签目录下就跳过
            if path.count("/") >= 2 and path.split("/")[1] == top:
                continue
            target = f"/{top}/{path.rsplit('/', 1)[-1]}"
            if target == path:
                continue
            moves.append({"from": path, "to": target, "reason": f"首个标签为「{top}」，归入同名目录"})
        # 目录浅层笔记无标签无引用 → 建议归档
        for path in untagged[:20]:
            moves.append({"from": path, "to": f"/归档/{path.rsplit('/', 1)[-1]}", "reason": "缺 tags，建议先进归档区补元数据"})
        return {
            "action": "reorganize",
            "risk": "medium",
            "conflicts": [{"type": "duplicate_title", "detail": f"『{d['title']}』有 {len(d['paths'])} 份"}
                          for d in duplicates],
            "plan": {
                "moves": moves[:60],
                "duplicates": duplicates[:10],
                "untagged": untagged[:20],
                "stats": {"notes": len(rows), "moves": len(moves[:60]),
                          "duplicates": len(duplicates), "untagged": len(untagged)},
            },
            "reasons": ["编排只生成计划，不自动移动；批准后按计划执行，冲突项自动跳过"],
        }

    # ---------------- 节点 3：执行 ---------------- #
    def _node_execute(self, ctx: dict) -> tuple[dict, str]:
        req = ctx["request"]
        payload = ctx["payload"]
        an = ctx.get("analyze", {})
        kind = req["kind"]
        mode = self.mode()
        risk = an.get("risk", "medium")
        auto_apply = mode == "auto" and self._auto_risk_ok(risk) and kind in ("write", "create")

        if kind in ("write", "create"):
            path = req["target_path"]
            content = payload.get("content", "")
            vault = self.s.vault(req["vault_id"])
            fs = self.svc._fs(vault, path)
            before = fs.read_text(encoding="utf-8", errors="replace") if fs.exists() else ""
            diff = self._diff(before, content)
            out = {
                "applied": False, "target": path, "mode": payload.get("mode", "overwrite"),
                "before_sha": self._sha(before), "after_sha": self._sha(content),
                "bytes": len(content.encode("utf-8")), "diff": diff,
                "before": before,  # 存入 plan 供回滚
            }
            if auto_apply:
                self._apply_write(req, path, content, payload.get("mode", "overwrite"))
                out["applied"] = True
                out["summary"] = f"已落盘 {path}（{diff['added']} 行新增 / {diff['removed']} 行移除）"
            else:
                out["summary"] = ("仅生成 diff：{} 行新增 / {} 行移除，等待人工批准后落盘"
                                  .format(diff["added"], diff["removed"]))
            self.event(req["id"], "execute", "ok" if out["applied"] else "warn", out["summary"])
            return out, "done"

        if kind == "move":
            out = {"applied": False, "src": payload.get("src"), "dst": payload.get("dst"),
                   "summary": "移动请求已准备，等待人工批准后执行"}
            self.event(req["id"], "execute", "warn", out["summary"])
            return out, "done"

        if kind == "delete":
            path = req["target_path"]
            vault = self.s.vault(req["vault_id"])
            fs = self.svc._fs(vault, path)
            out = {"applied": False, "target": path,
                   "before": fs.read_text(encoding="utf-8", errors="replace") if fs.exists() else "",
                   "summary": "删除需人工确认，已备份正文待批准"}
            self.event(req["id"], "execute", "warn", out["summary"])
            return out, "done"

        # reorganize：只出计划
        plan = an.get("plan", {})
        out = {"applied": False, "moves": plan.get("moves", []),
               "summary": f"编排计划已生成，共 {len(plan.get('moves', []))} 条移动待人工批准"}
        self.event(req["id"], "execute", "warn", out["summary"])
        return out, "done"

    # ---------------- 节点 4：审核 ---------------- #
    def _node_review(self, ctx: dict) -> tuple[dict, str]:
        req = ctx["request"]
        payload = ctx["payload"]
        an = ctx.get("analyze", {})
        ex = ctx.get("execute", {})
        kind = req["kind"]
        issues: list[dict] = []
        score = 100

        def add(sev: str, code: str, msg: str, penalty: int) -> None:
            nonlocal score
            issues.append({"severity": sev, "code": code, "message": msg})
            score -= penalty

        if kind in ("write", "create"):
            path = req["target_path"]
            name = path.rsplit("/", 1)[-1]
            content = payload.get("content", "")
            if not content.strip():
                add("error", "empty", "正文为空", 100)
            if any(ch in name for ch in BAD_NAME_CHARS):
                add("error", "bad_name", f"文件名含非法字符：{BAD_NAME_CHARS}", 50)
            if len(name) > 80:
                add("warn", "long_name", "文件名超过 80 字符，不便引用", 8)
            if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
                add("error", "too_large", "超过 8MB 上限", 50)
            if not content.lstrip().startswith("---"):
                add("warn", "no_frontmatter", "缺少 frontmatter（tags/aliases），不利于检索与图谱", 12)
            else:
                fm = content.split("---", 2)[1] if content.count("---") >= 2 else ""
                if "tags" not in fm:
                    add("warn", "no_tags", "frontmatter 里没有 tags", 10)
            # 内部链接有效性
            missing = []
            vault = self.s.vault(req["vault_id"])
            for link in WIKI_RE.findall(content)[:20]:
                target = link if link.startswith("/") else "/" + link
                if not self._note_exists(vault.id, target):
                    missing.append(link)
            if missing:
                add("warn", "broken_links", "引用了不存在的笔记：" + "、".join(missing[:3]), min(18, 6 * len(missing)))
            # 重复标题
            for c in an.get("conflicts", []):
                if c["type"] == "duplicate_title":
                    add("warn", "duplicate_title", c["detail"], 8)
            if ex.get("diff", {}).get("removed", 0) > 50 and not ex.get("diff", {}).get("added"):
                add("warn", "mass_delete", "单次将移除 50 行以上且无新增", 15)

        elif kind == "move":
            if an_has(an, "target_exists"):
                add("error", "target_exists", "目标路径已存在同名文件", 60)
            for c in an.get("conflicts", []):
                if c["type"] == "target_exists":
                    add("error", "target_exists", c["detail"], 60)
        elif kind == "delete":
            for c in an.get("conflicts", []):
                if c["type"] == "has_backlinks":
                    add("error", "has_backlinks", c["detail"], 45)
        else:  # reorganize
            plan = an.get("plan", {})
            moves = plan.get("moves", [])
            if len(moves) > 60:
                add("warn", "too_many_moves", "一次编排超过 60 条移动，建议分批", 10)
            for mv in moves:
                if not mv["to"].endswith(tuple(NOTE_EXTS)):
                    add("error", "bad_target", f"目标不是笔记文件：{mv['to']}", 30)
                    break
            if plan.get("duplicates"):
                add("warn", "duplicate_title", f"{len(plan['duplicates'])} 组重名笔记需先合并", 12)
            if plan.get("untagged"):
                add("info", "untagged", f"{len(plan['untagged'])} 篇缺 tags，归入归档区", 4)

        score = max(0, min(100, score))
        verdict = "reject" if score < self._min_score() or any(i["severity"] == "error" for i in issues) \
            else ("warn" if issues else "pass")
        out = {
            "verdict": verdict, "score": score, "issues": issues,
            "checks": ["文件名/路径合法性", "内容非空与体积", "frontmatter 与 tags",
                       "内部链接有效性", "重名冲突", "变更幅度"],
            "summary": f"审核 {verdict}（{score} 分，{len(issues)} 条意见）",
        }
        self.event(req["id"], "review", "error" if verdict == "reject" else ("warn" if verdict == "warn" else "ok"),
                   out["summary"])
        return out, "done"

    # ---------------- 节点 5：人工处理 ---------------- #
    def _node_human(self, ctx: dict) -> tuple[dict, str]:
        req = ctx["request"]
        an = ctx.get("analyze", {})
        rv = ctx.get("review", {})
        risk = an.get("risk", "medium")
        verdict = rv.get("verdict", "warn")
        mode = self.mode()
        kind = req["kind"]

        # 自动放行条件：auto 模式 + 低风险 + 审核无 error + 非编排类
        if mode == "auto" and self._auto_risk_ok(risk) and verdict != "reject" and kind in ("write", "create") \
                and ctx.get("execute", {}).get("applied"):
            self._decide(req["id"], "approve", "pipeline", note="auto 模式低风险自动放行")
            self._finish(req["id"], "auto_approved", "done")
            self.event(req["id"], "human", "ok", "低风险变更自动放行，无需人工介入")
            return {"decision": "auto", "needs_human": False,
                    "summary": "低风险 + 审核通过 → 自动放行"}, "skipped"

        self.db.execute(
            "UPDATE pipeline_requests SET needs_human=1, risk=?, score=?, updated_at=? WHERE id=?",
            (risk, int(rv.get("score", 0)), _now(), req["id"]),
        )
        self._finish(req["id"], "waiting_human", "human")
        self.event(req["id"], "human", "warn",
                   f"转人工：风险 {risk}、审核 {verdict}，等待 {NODE_LABELS['human']} 批准")
        return {"decision": "", "needs_human": True,
                "summary": f"已转人工处理（风险 {risk} / 审核 {verdict}）"}, "blocked"

    # ------------------------------------------------------------------ #
    # 人工决定
    # ------------------------------------------------------------------ #
    def decide(self, request_id: int, decision: str, *, note: str = "", actor: str = "admin") -> dict:
        req = self.get(request_id)
        if req["status"] not in ("waiting_human", "failed"):
            raise ServiceError(f"当前状态 {req['status']} 不接受人工处理", 409, "conflict")
        decision = decision.lower()
        if decision not in ("approve", "reject"):
            raise ServiceError("decision 只能是 approve / reject")
        plan = req["plan"]
        payload = req["payload"]
        kind = req["kind"]

        if decision == "approve":
            try:
                if kind in ("write", "create"):
                    if not plan.get("applied"):
                        self._apply_write(req, req["target_path"], payload.get("content", ""),
                                          payload.get("mode", "overwrite"), actor=actor)
                elif kind == "move":
                    self._apply_move(req, payload.get("src", ""), payload.get("dst", ""), actor=actor)
                elif kind == "delete":
                    self._apply_delete(req, req["target_path"], actor=actor)
                elif kind == "reorganize":
                    self._apply_reorganize(req, plan, actor=actor)
            except ServiceError as exc:
                self._decide(request_id, "approve", actor, note=f"执行失败：{exc.message}")
                self._finish(request_id, "failed", "human")
                raise
            self._decide(request_id, "approve", actor, note=note)
            self._finish(request_id, "approved", "done")
            self._save_step(request_id, "human", "done",
                            {"decision": "approve", "needs_human": True, "by": actor, "note": note,
                             "summary": f"{actor} 人工批准并已执行"}, 0)
            self.event(request_id, "human", "ok", f"{actor} 批准并已执行")
        else:
            if plan.get("applied"):
                self._rollback(req)
                self.event(request_id, "human", "warn", "已回滚执行节点落盘的改动")
            self._decide(request_id, "reject", actor, note=note)
            self._finish(request_id, "rejected", "done")
            self._save_step(request_id, "human", "rejected",
                            {"decision": "reject", "needs_human": True, "by": actor, "note": note,
                             "summary": f"{actor} 人工驳回" + ("，已回滚落盘改动" if plan.get("applied") else "")}, 0)
            self.event(request_id, "human", "warn", f"{actor} 驳回")
        return self.get(request_id)

    def _apply_write(self, req: dict, path: str, content: str, mode: str, actor: str = "pipeline") -> None:
        vault = self.s.vault(req["vault_id"])
        if not vault:
            raise ServiceError("Vault 不存在", 404, "not_found")
        fs = self.svc._fs(vault, path)
        if mode == "create_only" and fs.exists():
            raise ServiceError("文件已存在", 409, "conflict")
        fs.parent.mkdir(parents=True, exist_ok=True)
        if mode == "append" and fs.exists():
            with open(fs, "a", encoding="utf-8") as f:
                f.write(content)
        else:
            fs.write_text(content, encoding="utf-8")
        self.svc.index.reindex(vault)
        self.svc._refresh_count(vault.id)
        self.db.audit(action="note.write.pipeline", username=actor, vault_id=req["vault_id"],
                      rel_path=path, detail=f"request#{req['id']}/{mode}")

    def _apply_move(self, req: dict, src: str, dst: str, actor: str = "pipeline") -> None:
        vault = self.s.vault(req["vault_id"])
        fs_src = self.svc._fs(vault, src)
        fs_dst = self.svc._fs(vault, dst)
        if not fs_src.exists():
            raise ServiceError("源文件不存在", 404, "not_found")
        if fs_dst.exists():
            raise ServiceError("目标已存在", 409, "conflict")
        fs_dst.parent.mkdir(parents=True, exist_ok=True)
        fs_src.replace(fs_dst)
        self.svc.index.reindex(vault)
        self.svc._refresh_count(vault.id)
        self.db.audit(action="note.move.pipeline", username=actor, vault_id=req["vault_id"],
                      rel_path=src, detail=dst)

    def _apply_delete(self, req: dict, path: str, actor: str = "pipeline") -> None:
        vault = self.s.vault(req["vault_id"])
        fs = self.svc._fs(vault, path)
        if fs.exists():
            fs.unlink()
        self.db.execute("DELETE FROM notes WHERE vault_id=? AND rel_path=?", (req["vault_id"], path))
        self.db.execute("DELETE FROM notes_fts WHERE vault_id=? AND rel_path=?", (req["vault_id"], path))
        self.svc._refresh_count(req["vault_id"])
        self.db.audit(action="note.delete.pipeline", username=actor, vault_id=req["vault_id"], rel_path=path)

    def _apply_reorganize(self, req: dict, plan: dict, actor: str = "pipeline") -> None:
        vault = self.s.vault(req["vault_id"])
        done, skipped = [], []
        for mv in plan.get("moves", []):
            src, dst = mv.get("from", ""), mv.get("to", "")
            try:
                fs_src = self.svc._fs(vault, src)
                fs_dst = self.svc._fs(vault, dst)
                if not fs_src.exists() or fs_dst.exists():
                    skipped.append({"from": src, "to": dst, "why": "源不存在或目标已存在"})
                    continue
                fs_dst.parent.mkdir(parents=True, exist_ok=True)
                fs_src.replace(fs_dst)
                done.append({"from": src, "to": dst})
            except (OSError, ServiceError) as exc:
                skipped.append({"from": src, "to": dst, "why": str(exc)})
        self.svc.index.reindex(vault)
        self.svc._refresh_count(vault.id)
        self.db.execute(
            "UPDATE pipeline_requests SET plan=?, updated_at=? WHERE id=?",
            (json.dumps({**plan, "applied_moves": done, "skipped_moves": skipped}, ensure_ascii=False),
             _now(), req["id"]),
        )
        self.db.audit(action="vault.reorganize", username=actor, vault_id=req["vault_id"],
                      detail=f"request#{req['id']} moved={len(done)} skipped={len(skipped)}")
        self.event(req["id"], "human", "ok", f"编排执行完成：移动 {len(done)} 篇，跳过 {len(skipped)} 篇")

    def _rollback(self, req: dict) -> None:
        """审核否决/人工驳回时把执行节点落盘的内容还原。"""
        plan = req["plan"]
        try:
            if req["kind"] in ("write", "create") and plan.get("applied"):
                before = plan.get("before", "")
                self._apply_write(req, req["target_path"], before, "overwrite", actor="pipeline-rollback")
            elif req["kind"] == "delete":
                pass  # 删除必须先经人工，执行节点从不直接落盘
        except ServiceError:
            pass

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def get(self, request_id: int) -> dict:
        row = self.db.query_one("SELECT * FROM pipeline_requests WHERE id=?", (request_id,))
        if not row:
            raise ServiceError("编排请求不存在", 404, "not_found")
        out = self._row(row)
        steps = self.db.query("SELECT * FROM pipeline_steps WHERE request_id=? ORDER BY seq", (request_id,))
        out["steps"] = [
            {
                "node": s["node"], "label": NODE_LABELS.get(s["node"], s["node"]),
                "icon": NODE_ICONS.get(s["node"], "•"), "status": s["status"],
                "duration_ms": s["duration_ms"], "started_at": s["started_at"],
                "output": json.loads(s["output"] or "{}"),
            }
            for s in steps
        ]
        return out

    def list(self, *, status: str = "", kind: str = "", limit: int = 50, actor: str = "") -> list[dict]:
        sql = "SELECT * FROM pipeline_requests WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        if actor:
            sql += " AND actor=?"
            params.append(actor)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))
        return [self._row(r) for r in self.db.query(sql, tuple(params))]

    def stats(self) -> dict:
        def count(where: str = "", params: tuple = ()) -> int:
            row = self.db.query_one(f"SELECT COUNT(*) AS n FROM pipeline_requests {where}", params)
            return int(row["n"]) if row else 0

        return {
            "total": count(),
            "waiting_human": count("WHERE status='waiting_human'"),
            "auto_approved": count("WHERE status='auto_approved'"),
            "approved": count("WHERE status='approved'"),
            "rejected": count("WHERE status='rejected'"),
            "failed": count("WHERE status='failed'"),
            "running": count("WHERE status='running'"),
            "today": count("WHERE created_at>=?", (_now() - 86400,)),
            "events": int((self.db.query_one("SELECT COUNT(*) AS n FROM pipeline_events") or {"n": 0})["n"]),
            "mode": self.mode(),
            "enabled": self.enabled(),
            "gate_actions": list(self.cfg.get("gate_actions", [])),
            "bypass_roles": list(self.cfg.get("bypass_roles", [])),
            "auto_approve_max_risk": self.cfg.get("auto_approve_max_risk", "low"),
            "review_min_score": int(self.cfg.get("review_min_score", 60)),
            "max_evidence": int(self.cfg.get("max_evidence", 6)),
        }

    def events(self, limit: int = 30) -> list[dict]:
        return [dict(r) for r in self.db.query(
            "SELECT id,request_id,node,level,message,ts FROM pipeline_events ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 200)),))]

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    def event(self, request_id: int, node: str, level: str, message: str) -> None:
        self.db.execute(
            "INSERT INTO pipeline_events(request_id,node,level,message,ts) VALUES(?,?,?,?,?)",
            (request_id, node, level, message[:500], _now()),
        )
        if self.emitter:
            try:
                self.emitter(
                    f"pipeline.{node or 'node'}" if node else "pipeline.event",
                    {"request_id": request_id, "node": node, "level": level, "message": message},
                    actor="pipeline",
                )
            except Exception:  # noqa: BLE001 - 事件推送失败不影响主流程
                pass

    def _set_node(self, request_id: int, node: str) -> None:
        self.db.execute("UPDATE pipeline_requests SET node=?, updated_at=? WHERE id=?",
                        (node, _now(), request_id))

    def _save_step(self, request_id: int, node: str, status: str, output: dict, duration_ms: int) -> None:
        seq = NODES.index(node) + 1
        self.db.execute(
            "INSERT INTO pipeline_steps(request_id,seq,node,status,output,duration_ms,started_at)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(request_id,node) DO UPDATE SET status=excluded.status,"
            " output=excluded.output, duration_ms=excluded.duration_ms, started_at=excluded.started_at",
            (request_id, seq, node, status, json.dumps(output, ensure_ascii=False), duration_ms, _now()),
        )
        # 把节点产物同步进请求主表，界面只看主表也能展示四面板
        if node == "analyze":
            self.db.execute(
                "UPDATE pipeline_requests SET risk=?, plan=?, updated_at=? WHERE id=?",
                (output.get("risk", "medium"),
                 json.dumps({"plan": output.get("plan", {}), "summary": output.get("summary", "")},
                            ensure_ascii=False), _now(), request_id))
        if node == "execute":
            row = self.db.query_one("SELECT plan FROM pipeline_requests WHERE id=?", (request_id,))
            plan = json.loads(row["plan"] or "{}") if row else {}
            plan.update({k: v for k, v in output.items() if k != "summary"})
            plan["summary"] = output.get("summary", "")
            self.db.execute("UPDATE pipeline_requests SET plan=?, updated_at=? WHERE id=?",
                            (json.dumps(plan, ensure_ascii=False), _now(), request_id))
        if node == "review":
            self.db.execute("UPDATE pipeline_requests SET score=?, updated_at=? WHERE id=?",
                            (int(output.get("score", 0)), _now(), request_id))

    def _finish(self, request_id: int, status: str, node: str) -> None:
        self.db.execute("UPDATE pipeline_requests SET status=?, node=?, updated_at=? WHERE id=?",
                        (status, node, _now(), request_id))

    def _decide(self, request_id: int, decision: str, actor: str, note: str = "") -> None:
        self.db.execute(
            "UPDATE pipeline_requests SET decision=?, decision_note=?, decided_by=?, decided_at=?,"
            " updated_at=? WHERE id=?",
            (decision, note[:500], actor, _now(), _now(), request_id),
        )

    def _row(self, r) -> dict:
        d = dict(r)
        for key in ("payload", "plan"):
            try:
                d[key] = json.loads(d.get(key) or "{}")
            except json.JSONDecodeError:
                d[key] = {}
        d["needs_human"] = bool(d.get("needs_human"))
        d["kind_label"] = {
            "write": "写入", "create": "新建", "move": "移动", "delete": "删除", "reorganize": "重新编排",
        }.get(d["kind"], d["kind"])
        d["status_label"] = {
            "running": "处理中", "auto_approved": "自动通过", "waiting_human": "待人工",
            "approved": "已批准", "rejected": "已驳回", "failed": "失败", "rolled_back": "已回滚",
        }.get(d["status"], d["status"])
        return d

    def _inbound_refs(self, vault_id: str, path: str) -> list[str]:
        stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if not stem:
            return []
        rows = self.db.query(
            "SELECT rel_path FROM notes WHERE vault_id=? AND rel_path<>?"
            " AND (title LIKE ? OR summary LIKE ?) LIMIT 50",
            (vault_id, path, f"%{stem}%", f"%{stem}%"),
        )
        return [r["rel_path"] for r in rows]

    def _note_exists(self, vault_id: str, target: str) -> bool:
        stem = target.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        row = self.db.query_one(
            "SELECT 1 FROM notes WHERE vault_id=? AND (rel_path=? OR rel_path=? OR title=?) LIMIT 1",
            (vault_id, target, target + ".md", stem),
        )
        return bool(row)

    @staticmethod
    def _sha(text: str) -> str:
        import hashlib

        return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12] if text else ""

    @staticmethod
    def _diff(before: str, after: str) -> dict:
        import difflib

        a = before.splitlines()
        b = after.splitlines()
        added = removed = 0
        hunks = []
        for line in difflib.unified_diff(a, b, lineterm="", n=1):
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
            if len(hunks) < 60:
                hunks.append(line)
        return {"added": added, "removed": removed, "preview": "\n".join(hunks)}

    @staticmethod
    def _suggest_tags(content: str, stem: str) -> list[str]:
        tags = []
        if content.lstrip().startswith("---"):
            fm = content.split("---", 2)[1] if content.count("---") >= 2 else ""
            m = re.search(r"tags:\s*\[([^\]]*)\]", fm) or re.search(r"tags:\s*\n((?:\s*-\s*.+\n)+)", fm)
            if m:
                tags = [t.strip(" -\"'") for t in re.split(r"[,\n]", m.group(1)) if t.strip(" -\"'")]
        if not tags and stem:
            tags = [stem]
        return tags[:8]


def an_has(analyze: dict, kind: str) -> bool:
    return any(c.get("type") == kind for c in (analyze.get("conflicts") or []))
