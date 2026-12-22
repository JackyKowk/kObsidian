"""端到端联调脚本（对着已启动的服务跑）。

用法：python tests/smoke_e2e.py [http://127.0.0.1:8989]

覆盖：管理员登录 -> 建用户/授权 -> 签发 Key -> MCP 握手与读写 -> 越权拦截
-> 暂停服务后 Key 失效 -> 恢复 -> 上层调度 manifest/invoke -> 审计核查。
"""

from __future__ import annotations

import json
import sys
import uuid

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8989"
ADMIN_USER = "admin"
ADMIN_PASS = "kobs-admin"

ok_count = 0
fail_count = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global ok_count, fail_count
    if cond:
        ok_count += 1
        print(f"  [PASS] {name}")
    else:
        fail_count += 1
        print(f"  [FAIL] {name} {extra}")


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=20)

    print("1) 健康检查 / 元信息")
    r = c.get("/api/v1/health")
    check("health 200", r.status_code == 200, r.text[:200])
    meta = c.get("/api/v1/meta").json()
    check("meta 含 vaults", bool(meta.get("vaults")))
    vault_id = meta["vaults"][0]["id"]

    print("2) 管理员登录")
    r = c.post("/api/v1/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASS})
    check("登录 200", r.status_code == 200, r.text[:200])
    check("写入会话 Cookie", "kobs_session" in c.cookies)

    print("3) 创建用户并做目录级授权")
    uname = f"e2e_{uuid.uuid4().hex[:6]}"
    r = c.post(
        "/api/v1/users",
        json={
            "username": uname,
            "password": "Test12345",
            "role": "editor",
            "display_name": "联调测试账号",
            "root_vault": vault_id,
            "rules": [{"vault_id": vault_id, "path_prefix": "/", "can_read": True, "can_write": False}],
        },
    )
    check("建用户 200", r.status_code == 200, r.text[:300])
    user = r.json()["user"]
    uid = user["id"]

    r = c.put(
        f"/api/v1/users/{uid}/rules",
        json={"vault_id": vault_id, "path_prefix": "/技术知识", "can_read": True, "can_write": True},
    )
    check("授权 /技术知识 读写", r.status_code == 200, r.text[:200])

    print("4) 签发 API Key")
    r = c.post(f"/api/v1/users/{uid}/tokens", json={"name": "e2e"})
    check("签发 200", r.status_code == 200, r.text[:200])
    token = r.json()["token"]
    check("Key 前缀 kobs_", token.startswith("kobs_"))

    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    m = httpx.Client(base_url=BASE, timeout=20, headers=h)

    print("5) MCP 握手")
    sid = ""
    r = m.post(
        "/mcp-server-obsidian",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e"}}},
    )
    check("initialize 200", r.status_code == 200, r.text[:300])
    body = r.json()
    check("返回 serverInfo", body.get("result", {}).get("serverInfo", {}).get("name") == "kobsidian-manager")
    sid = r.headers.get("mcp-session-id", "")
    check("返回 Mcp-Session-Id", bool(sid))
    if sid:
        h["Mcp-Session-Id"] = sid

    r = m.post("/mcp-server-obsidian", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    check("notifications 202", r.status_code in (200, 202), str(r.status_code))

    r = m.post("/mcp-server-obsidian", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = [t["name"] for t in r.json()["result"]["tools"]]
    check("tools/list 含 12 个工具", len(tools) >= 12, str(tools))
    check("含 switch_vault", "switch_vault" in tools)

    print("6) list_vaults / switch_vault")
    r = m.post("/mcp-server-obsidian", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_vaults", "arguments": {}}})
    payload = json.loads(r.json()["result"]["content"][0]["text"])
    check("list_vaults 有库", bool(payload.get("vaults")), str(payload))
    r = m.post("/mcp-server-obsidian", json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "switch_vault", "arguments": {"vault": vault_id}}})
    check("switch_vault 成功", r.json()["result"]["isError"] is False, r.text[:200])

    print("7) 写入 / 读取")
    note_path = f"/技术知识/e2e-{uuid.uuid4().hex[:6]}.md"
    content = "---\ntags: [联调, 测试]\n---\n\n# 联调笔记\n\n这是 kObsidian 端到端测试写入的内容，用于验证权限与索引。\n"
    r = m.post(
        "/mcp-server-obsidian",
        json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "write_note", "arguments": {"path": note_path, "content": content, "mode": "create_only"}}},
    )
    check("write_note 成功", r.json()["result"]["isError"] is False, r.text[:300])
    r = m.post("/mcp-server-obsidian", json={"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "read_note", "arguments": {"path": note_path}}})
    got = json.loads(r.json()["result"]["content"][0]["text"])
    check("read_note 内容一致", got.get("content") == content, str(got)[:200])
    check("tags 解析", "联调" in got.get("tags", []), str(got.get("tags")))

    print("8) 越权：只读目录不可写")
    r = m.post(
        "/mcp-server-obsidian",
        json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "write_note", "arguments": {"path": "/业务知识/越权.md", "content": "x"}}},
    )
    res = r.json()["result"]
    check("越权写被拒", res["isError"] is True and "无权" in res["content"][0]["text"], str(res)[:200])

    print("9) 搜索")
    r = m.post("/mcp-server-obsidian", json={"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "search", "arguments": {"query": "端到端测试"}}})
    hits = json.loads(r.json()["result"]["content"][0]["text"])["results"]
    check("搜索命中新笔记", any(h["path"] == note_path for h in hits), str(hits)[:300])

    print("10) 暂停服务后 Key 立即失效")
    r = c.post(f"/api/v1/users/{uid}/suspend", json={"suspended": True})
    check("暂停 200", r.status_code == 200)
    r = m.post("/mcp-server-obsidian", json={"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
    check("暂停后 403", r.status_code == 403, f"{r.status_code} {r.text[:120]}")
    r = c.post(f"/api/v1/users/{uid}/suspend", json={"suspended": False})
    check("恢复 200", r.status_code == 200)
    r = m.post("/mcp-server-obsidian", json={"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    check("恢复后可用", r.status_code == 200, str(r.status_code))

    print("11) 上层调度：manifest + invoke")
    r = c.get("/api/v1/agent/manifest")
    man = r.json()
    check("manifest 200", r.status_code == 200)
    check("manifest 含 tools", len(man.get("tools", [])) >= 12)
    check("manifest 不泄露真实路径", "E:\\" not in json.dumps(man, ensure_ascii=False))
    r = c.post("/api/v1/agent/invoke", json={"tool": "list_dir", "arguments": {"path": "/"}, "vault": vault_id})
    check("invoke 200", r.status_code == 200, r.text[:200])
    check("invoke 返回 ok", r.json().get("ok") is True, r.text[:200])

    print("12) 维护巡检 & 审计")
    r = c.post(f"/api/v1/vaults/{vault_id}/maintain")
    check("巡检 200", r.status_code == 200, r.text[:200])
    r = c.get("/api/v1/audit", params={"limit": 50})
    actions = [a["action"] for a in r.json()["audit"]]
    check("审计含写入记录", any(a.startswith("note.write") or a.startswith("note.create") for a in actions), str(actions[:10]))

    print("13) 五节点编排闸门")
    r = c.get("/api/v1/console/pipeline/stats")
    check("控制台 stats 200", r.status_code == 200, r.text[:200])
    st = r.json()["stats"]
    check("stats 含 mode/enabled", "mode" in st and "enabled" in st, str(st))
    nodes = c.get("/api/v1/console/pipeline/nodes").json()["nodes"]
    check(
        "五节点齐全",
        [n["key"] for n in nodes] == ["retrieve", "analyze", "execute", "review", "human"],
        str([n["key"] for n in nodes]),
    )

    # 第三方 Key 写入：要么 auto_approved 落盘，要么转人工 pending
    p2 = f"/技术知识/e2e-pipe-{uuid.uuid4().hex[:6]}.md"
    r = m.post(
        "/mcp-server-obsidian",
        json={"jsonrpc": "2.0", "id": 20, "method": "tools/call",
              "params": {"name": "write_note", "arguments": {"path": p2, "content": "---\ntags: [联调]\n---\n\n# 编排闸门\n\n验证写入必经五节点。\n"}}},
    )
    pipe_body = json.loads(r.json()["result"]["content"][0]["text"])
    check("第三方写入带 pipeline 字段", "pipeline" in pipe_body, str(pipe_body)[:300])
    p1 = pipe_body.get("pipeline", {})
    check("pipeline 有五个 step", len(p1.get("steps", [])) == 5, str([s.get("node") for s in p1.get("steps", [])]))
    check("pipeline 状态合法", p1.get("status") in ("auto_approved", "approved", "waiting_human"), str(p1.get("status")))

    r = c.get(f"/api/v1/task/{p1.get('id')}")
    check("任务详情 200", r.status_code == 200, r.text[:200])
    task = r.json()["task"]
    check("任务含五节点摘要", len(task.get("nodes", [])) == 5, str(task.get("nodes"))[:300])

    # 统一入口：自然语言读（不产生任务号）
    r = c.post("/api/v1/task", json={"instruction": f"读一下 {note_path}", "vault_id": vault_id})
    tr = r.json()
    check("自然语言读取 200", r.status_code == 200 and tr.get("type") == "read", r.text[:200])
    check("读任务无 task_id", tr.get("task_id") is None, str(tr.get("task_id")))
    check("返回正文", "content" in (tr.get("result", {}).get("note") or {}), str(tr)[:200])

    # 统一入口：自然语言写入 → 第三方身份进五节点（admin 直写会 bypass，故用 Key 调）
    p3 = f"/技术知识/e2e-nl-{uuid.uuid4().hex[:6]}.md"
    r = httpx.post(
        f"{BASE}/api/v1/task",
        json={
            "instruction": f"新建 {p3}，内容：---\ntags: [联调]\n---\n\n# 自然语言写入\n\n统一入口测试。\n",
            "vault_id": vault_id,
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    tn = r.json()
    check("自然语言写入走编排", r.status_code == 200 and tn.get("type") == "write" and tn.get("task_id"), r.text[:300])
    check("写入任务五节点齐", len(tn.get("nodes", [])) == 5, str([n["node"] for n in tn.get("nodes", [])]))

    # 重新编排：一律转人工，管理员驳回不落盘
    r = c.post("/api/v1/task", json={"instruction": "重新编排根目录", "vault_id": vault_id, "path": "/"})
    check("发起重新编排 200", r.status_code == 200, r.text[:200])
    rq = r.json()
    check("重新编排转人工", rq["status"] == "waiting_human", str(rq.get("status")))
    check("重新编排带任务号", bool(rq.get("task_id")), str(rq.get("task_id")))
    r = c.post(f"/api/v1/task/{rq['task_id']}/decide", json={"decision": "reject", "note": "e2e 不动真实目录"})
    check("驳回 200", r.status_code == 200 and r.json()["status"] == "rejected", r.text[:200])
    r = c.post(f"/api/v1/task/{rq['task_id']}/decide", json={"decision": "approve"})
    check("重复决策 409", r.status_code == 409, str(r.status_code))

    # 内部端点不对外：第三方 Key 访问控制台接口必须 403
    r = httpx.get(f"{BASE}/api/v1/console/pipeline/stats", headers={"Authorization": f"Bearer {token}"}, timeout=10)
    check("控制台接口仅管理员", r.status_code == 403, str(r.status_code))
    r = httpx.post(f"{BASE}/api/v1/task/{rq['task_id']}/decide", json={"decision": "approve"}, headers={"Authorization": f"Bearer {token}"}, timeout=10)
    check("第三方无人工决策权", r.status_code == 403, str(r.status_code))

    print("14) 清理")
    m.request("POST", "/mcp-server-obsidian", json={"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "delete_note", "arguments": {"path": note_path}}})
    c.delete(f"/api/v1/vaults/{vault_id}/file", params={"path": note_path})
    c.delete(f"/api/v1/vaults/{vault_id}/file", params={"path": p2})
    c.delete(f"/api/v1/vaults/{vault_id}/file", params={"path": p3})
    r = c.delete(f"/api/v1/users/{uid}")
    check("删除测试用户", r.status_code == 200)

    print(f"\n结果：{ok_count} 通过 / {fail_count} 失败")
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
