"""统一任务入口：一句自然语言 → 意图识别 → 五节点编排（或直接读取）。

设计目标
--------
对外只暴露 **一个入口** ``/api/v1/task``，调用方不需要知道内部有几个节点、
更不需要拼内部端点。所有写入 / 删除 / 移动 / 重新编排都由网关自动路由进
检索 → 分析 → 执行 → 审核 → 人工 流水线；只读类指令直接返回内容。

    POST /api/v1/task   {"instruction": "把 /技术知识/示例笔记.md 里的要点补一条"
                         "，vault": "main"}
    GET  /api/v1/task/{id}     # 看进度（写类任务才需要）
    POST /api/v1/task/{id}/decide  {"decision": "approve"}   # 人工节点（管理员）
"""

from __future__ import annotations

import re
from typing import Any

from .service import Principal, Service, ServiceError

# 动作识别：顺序即优先级（先判断「改类」，再判断「读类」）
ACTION_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("reorganize", ("重新编排", "重整", "整理一下", "整理目录", "整理结构", "归类", "去重", "补标签",
                    "梳理目录", "重排")),
    ("delete", ("删除", "删掉", "干掉", "移除", "清理掉", "去掉")),
    ("move", ("移动到", "移动", "重命名", "改名", "挪到", "移到", "换目录", "归档到", "归到")),
    ("write", ("写入", "写到", "新建", "新增", "创建", "更新", "修改", "改成", "改为", "补充", "追加",
               "润色", "改写", "整理成", "生成", "保存", "落盘", "加一条", "加一节")),
    ("read", ("读取", "读一下", "读", "查看", "看一眼", "看看", "打开", "展示", "显示", "念一下", "列出")),
    ("search", ("检索", "搜索", "找一下", "找出", "查找", "查询", "有哪些", "相关的", "在哪")),
]

NOTE_EXTS = r"(?:md|markdown|txt|canvas)"
PATH_RE = re.compile(rf"/[\u4e00-\u9fa5A-Za-z0-9_\-./]*?\.{NOTE_EXTS}")
TARGET_RE = re.compile(rf"(?:到|至|放在|归到|挪到|移到)\s*(/[\u4e00-\u9fa5A-Za-z0-9_\-./]*?\.{NOTE_EXTS})")
QUOTED_RE = re.compile(r"[「『“\"](.+?)[」』”\"]", re.S)
CONTENT_MARKERS = ("内容：", "内容:", "正文：", "正文:", "改成：", "改为：", "补充：", "写：", "如下：", "：\n")
VERB_STRIP = re.compile(r"^(请|帮我|麻烦|把|将|给|我需要|需要)+")


def _mask(text: str) -> str:
    """把路径 / 引号内容挖空成等长空格，避免「/待归档草稿.md」里的「归档」被当成动词。"""
    chars = list(text)
    for rx in (PATH_RE, QUOTED_RE):
        for m in rx.finditer(text):
            for i in range(m.start(), m.end()):
                chars[i] = " "
    return "".join(chars)


def parse_intent(
    instruction: str,
    *,
    path: str = "",
    target_path: str = "",
    content: str = "",
) -> dict[str, Any]:
    """把自然语言指令解析成 {action, path, target_path, content, query, confidence, reasons}。"""
    text = (instruction or "").strip()
    masked = _mask(text)
    reasons: list[str] = []
    action = ""
    for name, words in ACTION_RULES:
        hit = next((w for w in words if w in masked), "")
        if hit:
            action = name
            reasons.append(f"命中动词「{hit}」")
            break
    if not action:
        # 只有路径：有扩展名 → 读；否则交给检索
        action = "read" if PATH_RE.search(text) else "search"
        reasons.append("未命中动词，按路径/关键词推断")

    found = PATH_RE.findall(text)
    m_target = TARGET_RE.search(text)
    inferred_target = m_target.group(1) if m_target else ""
    if action == "move" and len(found) >= 2:
        # 「把 A 移动到 B」：先出现的是源，后出现的是目标
        p = path or found[0]
        t = target_path or inferred_target or found[-1]
    else:
        p = path or (found[0] if found else "")
        t = target_path or inferred_target
    p, t = p.strip(), t.strip()

    body = content.strip()
    if not body:
        for marker in CONTENT_MARKERS:
            if marker in text:
                body = text.split(marker, 1)[1].strip()
                break
        if not body:
            m = QUOTED_RE.search(text)
            if m:
                body = m.group(1).strip()
        body = body.strip().strip("`").strip()

    query = text
    if action in ("search", "read") and not p:
        query = VERB_STRIP.sub("", text)
        for _, words in ACTION_RULES:
            for w in words:
                query = query.replace(w, " ")
        # 去掉口语尾缀，避免整句去搜（「示例相关的笔记」→「示例」）
        query = re.sub(r"[的和与及\s]*(相关|有关|相应)?[的和\s]*(笔记|文档|内容|资料|东西|文件)?[。！？!?]*$", "", query.strip())
        query = re.sub(r"^[的和与及\s]+", "", query).strip()
        query = query.strip(" ，。、：:？?") or text

    confidence = 0.45 + 0.25 * len(reasons) + (0.2 if p else 0) + (0.1 if body else 0)
    return {
        "action": action,
        "path": p,
        "target_path": t,
        "content": body,
        "query": query,
        "confidence": round(min(confidence, 0.98), 2),
        "reasons": reasons,
    }


class TaskGateway:
    """对外统一入口。读 → 直接返回；写类 → 一律交给五节点流水线。"""

    def __init__(self, svc: Service):
        self.svc = svc

    # ------------------------------------------------------------------ #
    @property
    def pipe(self):
        return self.svc.pipeline

    def _default_vault(self, principal: Principal, vault_id: str) -> str:
        if vault_id:
            return vault_id
        if principal.root_vault:
            return principal.root_vault
        vaults = self.svc.s.vaults()
        if not vaults:
            raise ServiceError("未登记任何 Vault", 503, "no_vault")
        return vaults[0].id

    # ------------------------------------------------------------------ #
    def submit(
        self,
        principal: Principal,
        instruction: str,
        *,
        vault_id: str = "",
        path: str = "",
        target_path: str = "",
        content: str = "",
        mode: str = "overwrite",
        ip: str = "",
    ) -> dict[str, Any]:
        if not (instruction or "").strip() and not (path and content):
            raise ServiceError("instruction 不能为空：用一句话说明要读、写、删还是整理", 400, "bad_request")

        intent = parse_intent(instruction, path=path, target_path=target_path, content=content)
        if content.strip():  # 显式正文优先
            intent["content"] = content
        vault = self._default_vault(principal, vault_id)
        action = intent["action"]

        if action == "search":
            hits = self.svc.search(principal, intent["query"], vault_id=vault, limit=20)
            return self._ok(
                "search",
                {"query": intent["query"], "count": len(hits), "results": hits},
                intent,
                msg=f"检索到 {len(hits)} 条相关笔记",
            )

        if action == "read":
            if not intent["path"]:
                hits = self.svc.search(principal, intent["query"], vault_id=vault, limit=10)
                return self._ok(
                    "search",
                    {"query": intent["query"], "count": len(hits), "results": hits},
                    intent,
                    msg="没给出明确路径，先按关键词检索",
                )
            note = self.svc.read_note(principal, vault, intent["path"], ip=ip)
            return self._ok("read", {"path": note["path"], "note": note}, intent,
                            msg=f"已读取 {note['path']}")

        # ---------- 以下为改类：一律进五节点流水线 ---------- #
        if action == "write":
            if not intent["path"]:
                raise ServiceError("请给出要写入的笔记路径，例如 /技术知识/示例笔记.md", 400, "missing_path")
            if not intent["content"]:
                raise ServiceError(
                    "请说明要写入的正文（可在 content 字段传入，或用「内容：…」写在指令里）",
                    400, "missing_content",
                )
            return self._submit_pipeline(
                principal,
                "write",
                lambda: self.pipe.submit_write(principal, vault, intent["path"], intent["content"],
                                              mode=mode, ip=ip),
                lambda: self.svc.write_note(principal, vault, intent["path"], intent["content"],
                                           mode=mode, ip=ip),
                "write" if self._exists(principal, vault, intent["path"]) else "create",
                intent,
            )

        if action == "delete":
            if not intent["path"]:
                raise ServiceError("请给出要删除的笔记路径", 400, "missing_path")
            return self._submit_pipeline(
                principal, "delete",
                lambda: self.pipe.submit_delete(principal, vault, intent["path"], ip=ip),
                lambda: self.svc.delete_note(principal, vault, intent["path"], ip=ip),
                "delete", intent,
            )

        if action == "move":
            if not intent["path"] or not intent["target_path"]:
                raise ServiceError("移动需要源路径和目标路径，例如「把 /A/x.md 移到 /B/x.md」", 400, "missing_path")
            return self._submit_pipeline(
                principal, "move",
                lambda: self.pipe.submit_move(principal, vault, intent["path"], intent["target_path"], ip=ip),
                lambda: self.svc.move_note(principal, vault, intent["path"], intent["target_path"], ip=ip),
                "move", intent,
            )

        if action == "reorganize":
            if self.pipe is None or not self.pipe.enabled():
                raise ServiceError("重新编排依赖编排引擎，当前未启用", 503, "pipeline_off")
            res = self.pipe.submit_reorganize(principal, vault, intent["path"] or "/",
                                              note=instruction[:200])
            return self._from_pipeline("reorganize", res, intent)

        raise ServiceError(f"无法识别的指令：{instruction[:50]}", 400, "bad_intent")

    # ------------------------------------------------------------------ #
    def _exists(self, principal: Principal, vault: str, vpath: str) -> bool:
        try:
            return self.svc._fs(self.svc.require(principal, vault, vpath, "write"), vpath).exists()
        except ServiceError:
            return False

    def _submit_pipeline(self, principal, kind, gated, direct, action, intent) -> dict:
        """有闸门→走流水线；无闸门（admin 直写 / 闸门关闭）→直接执行。"""
        should_gate = self.pipe is not None and self.pipe.should_gate(principal, action)
        if not should_gate:
            data = direct()
            return self._ok(kind, data, intent, msg="已直接执行（该身份不走编排流程）")
        return self._from_pipeline(kind, gated(), intent)

    def _from_pipeline(self, kind: str, res: dict, intent: dict) -> dict:
        req = res.get("pipeline") or {}
        status = req.get("status", "running")
        if req.get("id"):
            self._remember_intent(req["id"], intent)
        msg_map = {
            "auto_approved": f"已通过五节点并落盘（风险 {req.get('risk')}，审核 {req.get('score')} 分）",
            "approved": "已执行",
            "waiting_human": f"已提交审核，等待人工处理（风险 {req.get('risk')}，审核 {req.get('score')} 分）",
            "rejected": "已被人工驳回",
            "failed": "执行失败，可请管理员重试",
        }
        return {
            "task_id": req.get("id"),
            "type": kind,
            "status": status,
            "message": msg_map.get(status, status),
            "intent": intent,
            "result": {"pending": status in ("waiting_human", "running"), "pipeline": req},
            "nodes": self._node_digest(req),
        }

    def _ok(self, kind: str, data: dict, intent: dict, *, msg: str) -> dict:
        return {
            "task_id": None,
            "type": kind,
            "status": "done",
            "message": msg,
            "intent": intent,
            "result": data,
            "nodes": [],
        }

    @staticmethod
    def _node_digest(req: dict) -> list[dict]:
        return [
            {"node": s["node"], "label": s.get("label"), "icon": s.get("icon"),
             "status": s["status"], "summary": (s.get("output") or {}).get("summary", "")}
            for s in req.get("steps", [])
        ]

    # ------------------------------------------------------------------ #
    def _remember_intent(self, request_id: int, intent: dict) -> None:
        """把解析出的意图记进 payload，便于事后 `GET /task/{id}` 复核「AI 当时理解成了什么」。"""
        import json as _json

        try:
            row = self.svc.db.query_one("SELECT payload FROM pipeline_requests WHERE id=?", (request_id,))
            payload = _json.loads(row["payload"]) if row and row["payload"] else {}
            payload["intent"] = intent
            self.svc.db.execute("UPDATE pipeline_requests SET payload=? WHERE id=?",
                                (_json.dumps(payload, ensure_ascii=False), request_id))
        except Exception:  # noqa: BLE001 - 记录意图失败不影响主流程
            pass

    def get(self, principal: Principal, task_id: int) -> dict:
        if self.pipe is None:
            raise ServiceError("编排引擎未初始化", 503, "pipeline_off")
        req = self.pipe.get(task_id)
        if not principal.is_admin and req["actor"] != principal.username:
            raise ServiceError("无权查看他人的任务", 403, "forbidden")
        return {
            "task_id": req["id"],
            "type": req["kind"],
            "status": req["status"],
            "message": (req.get("plan") or {}).get("summary", ""),
            "intent": (req.get("payload") or {}).get("intent", {}),
            "result": {"pipeline": req},
            "nodes": self._node_digest(req),
        }

    def list(self, principal: Principal, *, status: str = "", limit: int = 20) -> list[dict]:
        if self.pipe is None:
            return []
        actor = "" if principal.is_admin else principal.username
        rows = self.pipe.list(status=status, limit=limit, actor=actor)
        return [
            {"task_id": r["id"], "type": r["kind"], "status": r["status"], "title": r["title"],
             "risk": r["risk"], "score": r["score"], "created_at": r["created_at"]}
            for r in rows
        ]

    def decide(self, principal: Principal, task_id: int, decision: str, note: str = "") -> dict:
        if self.pipe is None:
            raise ServiceError("编排引擎未初始化", 503, "pipeline_off")
        req = self.pipe.decide(task_id, decision, note=note, actor=principal.username)
        return {
            "task_id": req["id"], "type": req["kind"], "status": req["status"],
            "message": "已批准" if decision == "approve" else "已驳回",
            "result": {"pipeline": req}, "nodes": self._node_digest(req),
        }
