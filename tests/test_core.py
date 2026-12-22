"""核心单元测试：路径沙箱、口令/令牌、Frontmatter、ACL、索引与维护。

运行：.venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kobs.db import Database  # noqa: E402
from kobs.maintenance import Maintenance  # noqa: E402
from kobs.security import (  # noqa: E402
    PathEscapeError,
    hash_password,
    is_under,
    new_api_token,
    norm_vpath,
    sign_session,
    verify_password,
    verify_session,
    vpath_to_fs,
)
from kobs.service import Principal, Service, ServiceError  # noqa: E402
from kobs.pipeline import Pipeline  # noqa: E402
from kobs.task import TaskGateway, parse_intent  # noqa: E402
from kobs.settings import Settings, _deep_merge, DEFAULTS  # noqa: E402
from kobs.vaults import VaultIndex, parse_note, parse_frontmatter  # noqa: E402


class TestSecurity(unittest.TestCase):
    def test_password_roundtrip(self):
        h = hash_password("Abc12345")
        self.assertTrue(verify_password("Abc12345", h))
        self.assertFalse(verify_password("Abc12346", h))
        self.assertFalse(verify_password("", h))
        self.assertFalse(verify_password("Abc12345", "broken"))

    def test_token_unique(self):
        a, shown, ha = new_api_token()
        b, _, hb = new_api_token()
        self.assertNotEqual(a, b)
        self.assertNotEqual(ha, hb)
        self.assertTrue(shown.startswith("kobs_"))

    def test_token_is_32_chars(self):
        for _ in range(50):
            plain, shown, _ = new_api_token()
            self.assertEqual(len(plain), 32, msg=f"密钥长度应为 32，实际 {len(plain)}：{plain}")
            self.assertTrue(plain.startswith("kobs_"))
            # 仅含字母数字，便于贴进任意第三方配置
            self.assertTrue(all(c.isalnum() or c == "_" for c in plain))
            self.assertIn("…", shown)

    def test_session_sign_verify(self):
        secret = b"x" * 32
        tok = sign_session({"uid": 1}, secret, 60)
        self.assertEqual(verify_session(tok, secret)["uid"], 1)
        self.assertIsNone(verify_session(tok, b"y" * 32))
        self.assertIsNone(verify_session(tok + "x", secret))
        self.assertIsNone(verify_session(sign_session({"uid": 1}, secret, -10), secret))

    def test_norm_vpath(self):
        self.assertEqual(norm_vpath(""), "/")
        self.assertEqual(norm_vpath("/a/b/"), "/a/b")
        self.assertEqual(norm_vpath("a\\b"), "/a/b")
        self.assertEqual(norm_vpath("/a/./b"), "/a/b")
        with self.assertRaises(PathEscapeError):
            norm_vpath("/a/../etc/passwd")
        with self.assertRaises(PathEscapeError):
            norm_vpath("/../etc/passwd")
        with self.assertRaises(PathEscapeError):
            norm_vpath("C:/Windows/win.ini")
        with self.assertRaises(PathEscapeError):
            norm_vpath("/a/\x00b")

    def test_is_under(self):
        self.assertTrue(is_under("/a/b/c.md", "/"))
        self.assertTrue(is_under("/a/b", "/a/b"))
        self.assertTrue(is_under("/a/b/c.md", "/a"))
        self.assertFalse(is_under("/a/bc", "/a/b"))
        self.assertFalse(is_under("/x", "/a"))

    def test_vpath_to_fs_containment(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a").mkdir()
            self.assertEqual(vpath_to_fs(root, "/a"), (root / "a").resolve())
            with self.assertRaises(PathEscapeError):
                vpath_to_fs(root, "/../..")


class TestFrontmatter(unittest.TestCase):
    def test_parse(self):
        text = "---\ntitle: 光伏逆变器\ntags: [技术, 光伏]\n---\n\n# 正文标题\n\n参见 [[并网标准]] 与 [文档](docs/a.md)\n#现场 #运维/巡检\n"
        note = parse_note(text, "fallback")
        self.assertEqual(note.title, "光伏逆变器")
        self.assertTrue(note.fm_ok)
        self.assertIn("技术", note.tags)
        self.assertIn("现场", note.tags)
        self.assertIn("运维/巡检", note.tags)
        self.assertIn("并网标准", note.links)
        self.assertIn("docs/a.md", note.links)

    def test_broken_yaml(self):
        meta, body, ok, err = parse_frontmatter("---\na: [1,\n---\n正文")
        self.assertFalse(ok)
        self.assertTrue(err)

    def test_no_frontmatter_title_from_heading(self):
        note = parse_note("# 我的标题\n\n内容", "file")
        self.assertEqual(note.title, "我的标题")
        self.assertEqual(note.tags, [])


class TempVaultCase(unittest.TestCase):
    """搭一个临时 Vault + 服务实例。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kobs-test-"))
        vault_root = self.tmp / "vault"
        (vault_root / "技术知识").mkdir(parents=True)
        (vault_root / "业务知识").mkdir(parents=True)
        (vault_root / "欢迎.md").write_text("---\ntags: [入门]\n---\n\n# 欢迎\n\n请看 [[技术知识/并网]]。\n", encoding="utf-8")
        (vault_root / "技术知识" / "并网.md").write_text("---\ntags: [光伏]\n---\n\n# 并网标准\n\n内容 [[缺失的笔记]]。\n", encoding="utf-8")
        (vault_root / "业务知识" / "客户.md").write_text("---\ntags: [客户]\n---\n\n# 客户名录\n\n孤立笔记。\n", encoding="utf-8")

        raw = _deep_merge(
            DEFAULTS,
            {
                "data_dir": str(self.tmp / "data"),
                "vaults": [{"id": "T", "name": "测试库", "path": str(vault_root), "alias": "/", "enabled": True}],
            },
        )
        self.settings = Settings(raw=raw, config_path=self.tmp / "config.yaml")
        self.db = Database(self.settings.db_path)
        self.svc = Service(self.settings, self.db)
        self.svc.bootstrap()
        self.vault = self.settings.vault("T")
        self.index = VaultIndex(self.settings, self.db)
        self.index.reindex(self.vault, full=True)

        self.admin = self.db.query_one("SELECT * FROM users WHERE role='admin'")
        self.admin_p = Principal(user_id=self.admin["id"], username=self.admin["username"], role="admin")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestAclAndNotes(TempVaultCase):
    def test_user_gets_32_char_key_and_can_use_it(self):
        u = self.svc.create_user(username="tooluser", password="Abc12345", role="editor", root_vault="T")
        key = u.get("api_key")
        self.assertIsNotNone(key, "新建用户应自动签发 API Key")
        self.assertEqual(len(key["token"]), 32)

        p = self.svc.principal_from_api_key(key["token"])
        self.assertEqual(p.user_id, u["id"])
        self.assertEqual(p.kind, "api_key")
        # 用密钥直接读写，走同一套 ACL
        self.assertIn("并网标准", self.svc.read_note(p, "T", "/技术知识/并网.md")["content"])
        self.svc.write_note(p, "T", "/技术知识/密钥写入.md", "---\ntags: [k]\n---\n\n# 写入成功\n")

        # 轮换：旧密钥立即失效，新密钥可用且仍为 32 位
        new = self.svc.rotate_api_token(u["id"])
        self.assertEqual(len(new["token"]), 32)
        self.assertNotEqual(new["token"], key["token"])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.principal_from_api_key(key["token"])
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(self.svc.principal_from_api_key(new["token"]).user_id, u["id"])

    def test_ensure_api_token_only_when_missing(self):
        u = self.svc.create_user(username="keepkey", password="Abc12345", role="viewer", root_vault="T")
        self.assertIsNone(self.svc.ensure_api_token(u["id"]), "已有有效密钥时不应重复签发")
        self.svc.revoke_token(u["api_key"]["id"])
        again = self.svc.ensure_api_token(u["id"])
        self.assertIsNotNone(again)
        self.assertEqual(len(again["token"]), 32)
    def test_admin_can_read_anywhere(self):
        data = self.svc.read_note(self.admin_p, "T", "/技术知识/并网.md")
        self.assertIn("并网标准", data["content"])

    def test_editor_longest_prefix_wins(self):
        u = self.svc.create_user(username="editor1", password="Abc12345", role="editor", root_vault="T")
        uid = u["id"]
        # 根只读，/技术知识 可写
        self.svc.upsert_rule(uid, vault_id="T", path_prefix="/", can_read=True, can_write=False)
        self.svc.upsert_rule(uid, vault_id="T", path_prefix="/技术知识", can_read=True, can_write=True)
        p = Principal(user_id=uid, username="editor1", role="editor", root_vault="T")

        self.assertTrue(self.svc.can(p, "T", "/技术知识/并网.md", "write"))
        self.assertFalse(self.svc.can(p, "T", "/业务知识/客户.md", "write"))
        self.assertTrue(self.svc.can(p, "T", "/业务知识/客户.md", "read"))

        res = self.svc.write_note(p, "T", "/技术知识/新笔记.md", "---\ntags: [x]\n---\n\n# 新\n")
        self.assertTrue(res["created"])
        self.assertTrue((self.vault.path / "技术知识" / "新笔记.md").exists())

        with self.assertRaises(ServiceError) as ctx:
            self.svc.write_note(p, "T", "/业务知识/越权.md", "x")
        self.assertEqual(ctx.exception.status, 403)

    def test_no_rule_means_deny(self):
        u = self.svc.create_user(username="viewer1", password="Abc12345", role="viewer", root_vault="T", default_rules=[])
        p = Principal(user_id=u["id"], username="viewer1", role="viewer", root_vault="T")
        self.assertFalse(self.svc.can(p, "T", "/欢迎.md", "read"))
        with self.assertRaises(ServiceError):
            self.svc.read_note(p, "T", "/欢迎.md")

    def test_visible_vaults(self):
        u = self.svc.create_user(username="viewer2", password="Abc12345", role="viewer", root_vault="T")
        p = Principal(user_id=u["id"], username="viewer2", role="viewer", root_vault="T")
        self.assertEqual(self.svc.visible_vaults(p), ["T"])
        self.assertEqual(self.svc.visible_vaults(self.admin_p), ["T"])

    def test_suspend_blocks_login_and_token(self):
        u = self.svc.create_user(username="agent1", password="Abc12345", role="agent", root_vault="T")
        tok = self.svc.issue_api_token(u["id"], "test")["token"]
        self.assertEqual(self.svc.principal_from_api_key(tok).username, "agent1")
        self.svc.suspend_user(u["id"], True)
        with self.assertRaises(ServiceError) as ctx:
            self.svc.principal_from_api_key(tok)
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(ServiceError):
            self.svc.login("agent1", "Abc12345")

    def test_login_lockout(self):
        self.svc.create_user(username="lock1", password="Abc12345", role="viewer", root_vault="T")
        for _ in range(8):
            with self.assertRaises(ServiceError):
                self.svc.login("lock1", "wrong-pass")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.login("lock1", "Abc12345")
        self.assertEqual(ctx.exception.status, 429)

    def test_cannot_remove_last_admin(self):
        with self.assertRaises(ServiceError):
            self.svc.update_user(self.admin["id"], status="suspended")
        with self.assertRaises(ServiceError):
            self.svc.update_user(self.admin["id"], role="viewer")

    def test_path_escape_blocked(self):
        with self.assertRaises(ServiceError):
            self.svc.read_note(self.admin_p, "T", "/../../config.yaml")

    def test_search_respects_scope(self):
        u = self.svc.create_user(
            username="scoped", password="Abc12345", role="viewer", root_vault="T",
            default_rules=[{"vault_id": "T", "path_prefix": "/技术知识", "can_read": True, "can_write": False}],
        )
        p = Principal(user_id=u["id"], username="scoped", role="viewer", root_vault="T")
        hits = self.svc.search(p, "客户")
        self.assertEqual(hits, [])
        hits = self.svc.search(p, "并网")
        self.assertTrue(any(h["path"] == "/技术知识/并网.md" for h in hits))

    def test_write_triggers_index(self):
        self.svc.write_note(self.admin_p, "T", "/业务知识/新客户.md", "# 新客户\n\n一家做储能的公司。")
        row = self.index.note_row("T", "/业务知识/新客户.md")
        self.assertIsNotNone(row)
        hits = self.svc.search(self.admin_p, "储能")
        self.assertTrue(any(h["path"] == "/业务知识/新客户.md" for h in hits))

    def test_delete_and_move(self):
        self.svc.write_note(self.admin_p, "T", "/业务知识/临时.md", "# 临时\n内容")
        self.svc.move_note(self.admin_p, "T", "/业务知识/临时.md", "/技术知识/归档.md")
        self.assertFalse((self.vault.path / "业务知识" / "临时.md").exists())
        self.assertTrue((self.vault.path / "技术知识" / "归档.md").exists())
        self.svc.delete_note(self.admin_p, "T", "/技术知识/归档.md")
        self.assertIsNone(self.index.note_row("T", "/技术知识/归档.md"))


class TestPipeline(TempVaultCase):
    """五节点编排：写入/移动/删除/重新编排都要过闸门。"""

    def setUp(self):
        super().setUp()
        self.pipe = Pipeline(self.svc)
        self.svc.pipeline = self.pipe
        u = self.svc.create_user(username="aiwriter", password="Abc12345", role="agent", root_vault="T")
        self.ai_id = u["id"]
        # agent 默认只读，这里显式给 /技术知识 写权限，模拟「AI 只往草稿目录写」
        self.svc.upsert_rule(self.ai_id, vault_id="T", path_prefix="/技术知识", can_read=True, can_write=True)
        self.ai = Principal(user_id=self.ai_id, username="aiwriter", role="agent",
                            root_vault="T", kind="api_key")
        self.tech = self.vault.path / "技术知识"

    def test_low_risk_write_auto_approved_and_landed(self):
        res = self.svc.write_note(self.ai, "T", "/技术知识/AI新稿.md",
                                  "---\ntags: [光伏]\n---\n\n# AI 新稿\n\n并网逆变器说明。\n")
        self.assertTrue(res.get("pending"))
        req = res["pipeline"]
        self.assertEqual(req["kind"], "write")
        self.assertEqual([s["node"] for s in req["steps"]], ["retrieve", "analyze", "execute", "review", "human"])
        self.assertEqual(req["status"], "auto_approved")
        # 自动放行后内容可读
        self.assertIn("并网逆变器说明", self.svc.read_note(self.admin_p, "T", "/技术知识/AI新稿.md")["content"])

    def test_empty_content_goes_to_human_and_blocks_write(self):
        res = self.svc.write_note(self.ai, "T", "/技术知识/空稿.md", "   ")
        req = res["pipeline"]
        self.assertEqual(req["status"], "waiting_human")
        human = [s for s in req["steps"] if s["node"] == "human"][0]
        self.assertEqual(human["status"], "blocked")
        self.assertFalse((self.vault.path / "技术知识" / "空稿.md").exists())
        review = [s for s in req["steps"] if s["node"] == "review"][0]["output"]
        self.assertEqual(review["verdict"], "reject")

    def test_strict_mode_requires_human_approve(self):
        self.svc.s.raw["pipeline"]["mode"] = "strict"
        res = self.svc.write_note(self.ai, "T", "/技术知识/待批.md",
                                  "---\ntags: [x]\n---\n\n# 待批\n\n人工确认后才落盘。\n")
        req = res["pipeline"]
        self.assertEqual(req["status"], "waiting_human")
        self.assertFalse((self.vault.path / "技术知识" / "待批.md").exists())
        # 人工批准 → 落盘
        done = self.pipe.decide(req["id"], "approve", note="看过了", actor="admin")
        self.assertEqual(done["status"], "approved")
        self.assertTrue((self.vault.path / "技术知识" / "待批.md").exists())
        self.assertIn("人工确认后才落盘", self.svc.read_note(self.admin_p, "T", "/技术知识/待批.md")["content"])

    def test_reject_rolls_back_auto_applied_write(self):
        self.svc.s.raw["pipeline"]["auto_approve_max_risk"] = "low"
        res = self.svc.write_note(self.ai, "T", "/技术知识/回滚.md",
                                  "---\ntags: [x]\n---\n\n# 回滚\n\n原始内容。\n")
        self.assertEqual(res["pipeline"]["status"], "auto_approved")
        self.assertTrue((self.vault.path / "技术知识" / "回滚.md").exists())
        # 造一个新请求（覆盖写，风险 medium）→ 转人工 → 驳回 → 不改变原内容
        res2 = self.svc.write_note(self.ai, "T", "/技术知识/回滚.md",
                                   "---\ntags: [x]\n---\n\n# 回滚\n\n换掉。\n")
        self.assertEqual(res2["pipeline"]["status"], "waiting_human")
        self.pipe.decide(res2["pipeline"]["id"], "reject", note="不需要改", actor="admin")
        self.assertIn("原始内容", self.svc.read_note(self.admin_p, "T", "/技术知识/回滚.md")["content"])

    def test_delete_with_backlinks_needs_human(self):
        res = self.svc.delete_note(self.ai, "T", "/技术知识/并网.md")
        req = res["pipeline"]
        self.assertEqual(req["status"], "waiting_human")
        self.assertEqual(req["risk"], "high")
        self.assertTrue((self.vault.path / "技术知识" / "并网.md").exists())  # 没批准就不删

    def test_reorganize_builds_plan_and_waits_human(self):
        res = self.pipe.submit_reorganize(self.ai, "T", "/")
        req = res["pipeline"]
        self.assertEqual(req["kind"], "reorganize")
        self.assertEqual(req["status"], "waiting_human")
        plan = req["plan"]["plan"]
        self.assertIn("moves", plan)
        # 相册式：批准后按计划移动，且不存在的源自动跳过
        done = self.pipe.decide(req["id"], "approve", note="按计划", actor="admin")
        self.assertEqual(done["status"], "approved")

    def test_admin_bypasses_pipeline(self):
        res = self.svc.write_note(self.admin_p, "T", "/业务知识/管理员直写.md", "# 直写\n")
        self.assertIn("created", res)
        self.assertNotIn("pipeline", res)
        self.assertFalse(self.pipe.should_gate(self.admin_p, "write"))
        self.assertTrue(self.pipe.should_gate(self.ai, "write"))

    def test_pipeline_off_disables_gate(self):
        self.svc.s.raw["pipeline"]["mode"] = "off"
        res = self.svc.write_note(self.ai, "T", "/技术知识/关闭闸门.md", "# 关闭\n")
        self.assertNotIn("pipeline", res)
        self.assertTrue((self.vault.path / "技术知识" / "关闭闸门.md").exists())


class TestTaskGateway(TempVaultCase):
    """统一入口：一句话 → 意图 → 读直返 / 改类进五节点。"""

    def setUp(self):
        super().setUp()
        self.pipe = Pipeline(self.svc)
        self.svc.pipeline = self.pipe
        u = self.svc.create_user(username="nlbot", password="Abc12345", role="agent", root_vault="T")
        self.svc.upsert_rule(u["id"], vault_id="T", path_prefix="/技术知识", can_read=True, can_write=True)
        self.ai = Principal(user_id=u["id"], username="nlbot", role="agent", root_vault="T", kind="api_key")
        self.gw = TaskGateway(self.svc)

    def test_parse_moves_and_write(self):
        it = parse_intent("把 /业务知识/客户.md 移动到 /技术知识/客户.md")
        self.assertEqual((it["action"], it["path"], it["target_path"]),
                         ("move", "/业务知识/客户.md", "/技术知识/客户.md"))
        it = parse_intent("更新 /技术知识/并网.md 的验收标准，内容：24 小时内完成复测")
        self.assertEqual(it["action"], "write")
        self.assertIn("24 小时", it["content"])
        it = parse_intent("帮我看看 /技术知识/并网.md")
        self.assertEqual(it["action"], "read")
        it = parse_intent("整理一下根目录")
        self.assertEqual(it["action"], "reorganize")

    def test_path_words_do_not_override_verb(self):
        # 路径里的「归档」「删除」等词不能抢走真正的动词
        it = parse_intent("删除 /技术知识/待归档草稿.md")
        self.assertEqual((it["action"], it["path"]), ("delete", "/技术知识/待归档草稿.md"))
        it = parse_intent("读一下 /技术知识/更新记录.md")
        self.assertEqual(it["action"], "read")

    def test_read_returns_content_without_task(self):
        res = self.gw.submit(self.ai, "读一下 /技术知识/并网.md")
        self.assertEqual(res["type"], "read")
        self.assertIsNone(res["task_id"])
        self.assertIn("并网", res["result"]["note"]["content"])

    def test_write_routes_into_pipeline(self):
        res = self.gw.submit(
            self.ai,
            "把 /技术知识/NL稿.md 建一下，内容：---\ntags: [自然语言]\n---\n\n# NL 稿\n\n一句话生成的正文。\n",
        )
        self.assertEqual(res["type"], "write")
        self.assertIsNotNone(res["task_id"])
        self.assertEqual(res["status"], "auto_approved")
        self.assertEqual(len(res["nodes"]), 5)
        self.assertTrue((self.vault.path / "技术知识" / "NL稿.md").exists())
        got = self.gw.get(self.ai, res["task_id"])
        self.assertEqual(got["intent"]["action"], "write")
        self.assertEqual(got["status"], "auto_approved")

    def test_write_without_content_is_rejected(self):
        with self.assertRaises(ServiceError) as ctx:
            self.gw.submit(self.ai, "更新 /技术知识/并网.md")
        self.assertEqual(ctx.exception.code, "missing_content")

    def test_search_intent(self):
        res = self.gw.submit(self.ai, "找一下并网相关的笔记")
        self.assertIn(res["type"], ("search", "read"))
        self.assertGreaterEqual(res["result"].get("count", 0), 1)

    def test_admin_goes_direct(self):
        res = self.gw.submit(self.admin_p, "新建 /业务知识/管理员NL.md，内容：# 直写\n")
        self.assertEqual(res["type"], "write")
        self.assertIsNone(res["task_id"])
        self.assertTrue((self.vault.path / "业务知识" / "管理员NL.md").exists())

    def test_decide_from_gateway(self):
        self.svc.s.raw["pipeline"]["mode"] = "strict"
        res = self.gw.submit(self.ai, "写入 /技术知识/待批NL.md，内容：---\ntags: [x]\n---\n\n# 待批\n\n正文。\n")
        self.assertEqual(res["status"], "waiting_human")
        done = self.gw.decide(self.admin_p, res["task_id"], "approve", note="ok")
        self.assertEqual(done["status"], "approved")
        self.assertTrue((self.vault.path / "技术知识" / "待批NL.md").exists())


class TestIndexAndMaintenance(TempVaultCase):
    def test_incremental_index(self):
        first = self.index.reindex(self.vault)
        self.assertEqual((first.added, first.updated, first.removed), (0, 0, 0))
        f = self.vault.path / "技术知识" / "新增.md"
        f.write_text("# 新增\n\n内容", encoding="utf-8")
        second = self.index.reindex(self.vault)
        self.assertEqual(second.added, 1)
        f.unlink()
        third = self.index.reindex(self.vault)
        self.assertEqual(third.removed, 1)

    def test_maintenance_detects_issues(self):
        m = Maintenance(self.settings, self.db)
        res = m.run(self.vault)
        names = {i.check_name for i in res.issues}
        self.assertIn("broken_links", names)      # [[缺失的笔记]]
        self.assertIn("orphan_notes", names)      # 业务知识/客户.md
        self.assertGreaterEqual(res.counts.get("orphan_notes", 0), 1)
        # 重复运行不重复记问题
        m.run(self.vault)
        rows = self.db.query("SELECT COUNT(*) AS n FROM maintenance_issues WHERE resolved=0 AND check_name='broken_links'")
        self.assertEqual(rows[0]["n"], 1)

    def test_orphan_not_flagged_for_index_notes(self):
        m = Maintenance(self.settings, self.db)
        res = m.run(self.vault)
        orphans = [i.rel_path for i in res.issues if i.check_name == "orphan_notes"]
        self.assertNotIn("/欢迎.md", orphans)


class TestSettings(unittest.TestCase):
    def test_defaults_and_env_override(self):
        s = Settings(raw=_deep_merge(DEFAULTS, {"vaults": []}), config_path=Path("x.yaml"))
        self.assertEqual(s.default_vault_id(), "")
        os.environ["KOBS_PORT"] = "9999"
        try:
            from kobs.settings import load_config

            self.assertEqual(load_config(Path("nonexist.yaml")).server["port"], 9999)
        finally:
            os.environ.pop("KOBS_PORT", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
