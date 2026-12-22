"""命令行工具：kobs <command>。

常用：
    python -m kobs.cli init                     # 生成 config.yaml 并初始化数据库
    python -m kobs.cli serve                    # 启动 API + 管理界面 + 后台守护
    python -m kobs.cli daemon                   # 仅运行后台守护（无 HTTP）
    python -m kobs.cli vault list               # 查看已登记 Vault
    python -m kobs.cli index --vault main --full
    python -m kobs.cli sync --vault main
    python -m kobs.cli maintain --vault main
    python -m kobs.cli ai run --limit 10
    python -m kobs.cli user list|add|passwd|token
    python -m kobs.cli token create --user rag-bot --name rag
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
import time
from pathlib import Path

from .agent_api import EventBus
from .ai_enrich import AIEnricher
from .db import Database
from .git_sync import GitSync
from .maintenance import Maintenance
from .scheduler import Scheduler
from .service import Principal, Service, ServiceError
from .settings import BASE_DIR, DEFAULT_CONFIG_PATH, get_settings
from .vaults import VaultIndex


def _svc() -> Service:
    s = get_settings()
    db = Database(s.db_path)
    svc = Service(s, db)
    svc.bootstrap()
    return svc


def _admin(svc: Service) -> Principal:
    row = svc.db.query_one("SELECT * FROM users WHERE role='admin' ORDER BY id LIMIT 1")
    if not row:
        raise SystemExit("没有管理员账号，请先运行 kobs init")
    return Principal(user_id=row["id"], username=row["username"], role="admin", kind="system")


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


# --------------------------------------------------------------------------- #
def cmd_init(args) -> int:
    target = DEFAULT_CONFIG_PATH
    if target.exists() and not args.force:
        print(f"配置已存在：{target}（--force 覆盖）")
    else:
        example = BASE_DIR / "config.example.yaml"
        if not example.exists():
            print("缺少 config.example.yaml")
            return 1
        target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"已生成配置：{target}")
    svc = _svc()
    print(f"数据库就绪：{svc.s.db_path}")
    row = svc.db.query_one("SELECT username FROM users WHERE role='admin' LIMIT 1")
    if row:
        print(f"管理员账号：{row['username']}")
    pwd = svc.db.kv_get("bootstrap_password_plain")
    if pwd:
        print(f"初始口令：{pwd}（登录后请立即修改）")
    vaults = svc.s.vaults()
    if not vaults:
        print("提示：config.yaml 的 vaults 为空，请先登记至少一个 Vault")
    return 0


def cmd_serve(args) -> int:
    import uvicorn

    s = get_settings()
    host = args.host or s.server.get("host", "127.0.0.1")
    port = int(args.port or s.server.get("port", 8989))
    if args.no_scheduler:
        import os

        os.environ["KOBS_NO_SCHEDULER"] = "1"
    print(f"kObsidian -> http://{host}:{port}")
    uvicorn.run("kobs.api:app", host=host, port=port, log_level="info")
    return 0


def cmd_daemon(args) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = get_settings()
    db = Database(s.db_path)
    svc = Service(s, db)
    svc.bootstrap()
    events = EventBus(s, svc)
    events.start()
    sch = Scheduler(s, db, svc, events)
    sch.register_defaults()
    sch.start()
    print("后台守护已启动，Ctrl+C 退出")
    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        sch.stop()
        events.stop()
        print("已退出")
    return 0


def cmd_vault(args) -> int:
    s = get_settings()
    if args.action in ("list", "ls"):
        rows = []
        idx = VaultIndex(s, Database(s.db_path))
        for v in s.vaults():
            st = idx.state(v.id)
            rows.append(
                {
                    "id": v.id,
                    "name": v.name,
                    "alias": v.alias,
                    "enabled": v.enabled,
                    "exists": v.path.exists(),
                    "git_remote": bool((v.git or {}).get("remote")),
                    "note_count": st.get("note_count", 0),
                    "status": st.get("status", "unindexed"),
                }
            )
        _print(rows)
        return 0
    if args.action == "path":
        v = s.vault(args.id)
        if not v:
            print("Vault 不存在")
            return 1
        print(v.path)  # 仅供运维在本机查看
        return 0
    print("用法：kobs vault list|path")
    return 1


def cmd_index(args) -> int:
    svc = _svc()
    targets = [svc.s.vault(args.vault)] if args.vault else [v for v in svc.s.vaults() if v.enabled]
    out = []
    for v in targets:
        if not v:
            print("Vault 不存在")
            return 1
        res = svc.index.reindex(v, full=args.full)
        out.append(res.as_dict())
    _print(out)
    return 0


def cmd_sync(args) -> int:
    svc = _svc()
    git = GitSync(svc.s)
    targets = [svc.s.vault(args.vault)] if args.vault else [v for v in svc.s.vaults() if v.enabled]
    out = []
    for v in targets:
        if not v:
            print("Vault 不存在")
            return 1
        rep = git.sync(v, commit=not args.no_commit, pull=not args.no_pull, push=not args.no_push, message=args.message)
        out.append({"report": rep.as_dict(), "info": git.info(v)})
    _print(out)
    return 0


def cmd_maintain(args) -> int:
    svc = _svc()
    m = Maintenance(svc.s, svc.db)
    targets = [svc.s.vault(args.vault)] if args.vault else [v for v in svc.s.vaults() if v.enabled]
    out = []
    for v in targets:
        if not v:
            print("Vault 不存在")
            return 1
        out.append(m.run(v).as_dict())
    _print(out)
    return 0


def cmd_ai(args) -> int:
    svc = _svc()
    enr = AIEnricher(svc.s, svc.db)
    if args.action == "run":
        _print(enr.process_batch(limit=args.limit))
        return 0
    if args.action == "enqueue":
        total = 0
        for v in svc.s.vaults():
            if v.enabled:
                total += enr.enqueue_missing(v, limit=args.limit)
        print(f"已入队 {total} 篇，待处理 {enr.pending_count()}")
        return 0
    if args.action == "status":
        _print({"provider": enr.provider, "available": enr.available(), "pending": enr.pending_count()})
        return 0
    print("用法：kobs ai run|enqueue|status")
    return 1


def cmd_user(args) -> int:
    svc = _svc()
    if args.action == "list":
        _print(svc.list_users())
        return 0
    if args.action == "add":
        pwd = args.password or _prompt_new_password()
        u = svc.create_user(
            username=args.username,
            password=pwd,
            role=args.role,
            display_name=args.display or "",
            root_vault=args.vault or "",
            note=args.note or "",
        )
        key = u.pop("api_key", None)
        _print(u)
        print(f"初始口令：{pwd}")
        if key:
            print(f"API Key（{len(key['token'])} 位，仅显示一次）：{key['token']}")
        return 0
    if args.action == "passwd":
        row = svc.get_user_by_name(args.username)
        if not row:
            print("用户不存在")
            return 1
        pwd = args.password or _prompt_new_password()
        svc.set_password(row["id"], pwd, must_change=not args.no_force_change)
        print("口令已更新")
        return 0
    if args.action == "suspend":
        row = svc.get_user_by_name(args.username)
        if not row:
            print("用户不存在")
            return 1
        _print(svc.suspend_user(row["id"], True))
        return 0
    if args.action == "resume":
        row = svc.get_user_by_name(args.username)
        if not row:
            print("用户不存在")
            return 1
        _print(svc.suspend_user(row["id"], False))
        return 0
    if args.action == "grant":
        row = svc.get_user_by_name(args.username)
        if not row:
            print("用户不存在")
            return 1
        _print(
            svc.upsert_rule(
                row["id"],
                vault_id=args.vault,
                path_prefix=args.path,
                can_read=not args.no_read,
                can_write=args.write,
            )
        )
        return 0
    print("用法：kobs user list|add|passwd|suspend|resume|grant")
    return 1


def cmd_token(args) -> int:
    svc = _svc()
    if args.action == "create":
        row = svc.get_user_by_name(args.user)
        if not row:
            print("用户不存在")
            return 1
        tok = svc.issue_api_token(row["id"], args.name)
        print(f"API Key（{len(tok['token'])} 位，仅显示一次）：")
        print(tok["token"])
        return 0
    if args.action == "rotate":
        row = svc.get_user_by_name(args.user)
        if not row:
            print("用户不存在")
            return 1
        tok = svc.rotate_api_token(row["id"], args.name)
        print(f"旧密钥已作废，新 API Key（{len(tok['token'])} 位，仅显示一次）：")
        print(tok["token"])
        return 0
    if args.action == "ensure":
        # 为所有还没有有效密钥的用户补发一把，输出到 data/keys/*.key
        created = _ensure_all_keys(svc)
        print(f"补发 {len(created)} 把密钥")
        for name, path in created:
            print(f"  - {name}: {path}")
        return 0
    if args.action == "list":
        _print(svc.list_tokens())
        return 0
    if args.action == "revoke":
        svc.revoke_token(args.id)
        print("已吊销")
        return 0
    print("用法：kobs token create|list|revoke")
    return 1


def _ensure_all_keys(svc) -> list[tuple[str, str]]:
    """给所有还没有有效密钥的活跃用户补发 32 位密钥，并落盘到 data/keys/<user>.key。"""
    keydir = Path(svc.s.data_dir) / "keys"
    keydir.mkdir(parents=True, exist_ok=True)
    made: list[tuple[str, str]] = []
    for u in svc.list_users():
        if u.get("status") != "active":
            continue
        tok = svc.ensure_api_token(u["id"], "default")
        if not tok:
            continue
        p = keydir / f"{u['username']}.key"
        p.write_text(tok["token"] + "\n", encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        made.append((u["username"], str(p)))
    return made


def cmd_status(args) -> int:
    svc = _svc()
    s = svc.s
    idx = VaultIndex(s, svc.db)
    print(f"服务版本：{svc.__module__} 数据库 {s.db_path}")
    print(f"Vault：{len(s.vaults())} 个，用户：{len(svc.list_users())} 个")
    for v in s.vaults():
        st = idx.state(v.id)
        print(f"  - {v.id}: {st.get('note_count', 0)} 篇 / {st.get('status', 'unindexed')}")
    print(f"AI：{'启用' if svc.s.ai_cfg.get('enabled') else '停用'}（provider={svc.s.ai_cfg.get('provider')}）")
    return 0


def cmd_pipe(args) -> int:
    """五节点编排：查看 / 批准 / 驳回 / 发起重新编排。"""
    from .pipeline import Pipeline
    from .service import Principal

    svc = _svc()
    pipe = Pipeline(svc)
    svc.pipeline = pipe
    actor = Principal(user_id=None, username="cli", role="admin", root_vault="", kind="system")

    if args.action == "list":
        rows = pipe.list(status=args.status or "", limit=args.limit)
        if not rows:
            print("暂无编排请求")
            return 0
        print(f"{'#':>4}  {'类型':<8} {'状态':<14} {'风险':<7} {'分':>4}  标题")
        for r in rows:
            print(f"{r['id']:>4}  {r['kind']:<8} {r['status']:<14} {str(r['risk']):<7} {str(r['score']):>4}  {r['title']}")
        return 0

    if args.action == "show":
        r = pipe.get(args.id)
        print(f"#{r['id']} {r['kind']} / {r['status']} 风险={r['risk']} 评分={r['score']} 发起人={r['actor']}")
        print(f"标题：{r['title']}  目标：{r['target_path']}")
        for st in r["steps"]:
            print(f"  {st['icon']} {st['label']:<10} {st['status']:<8} {st['duration_ms'] or 0:>5} ms  {(st['output'] or {}).get('summary', '')}")
        if r.get("decision"):
            print(f"人工结论：{r['decision']} by {r['decided_by']}（{r.get('decision_note', '')}）")
        return 0

    if args.action in ("approve", "reject"):
        r = pipe.decide(args.id, args.action, note=args.note or "", actor="cli")
        print(f"#{r['id']} → {r['status']}")
        return 0

    if args.action == "run":
        vault = args.vault or (svc.s.vaults()[0].id if svc.s.vaults() else "")
        r = pipe.submit_reorganize(actor, vault, args.path or "/", note=args.note or "")["pipeline"]
        print(f"已发起 #{r['id']}：{r['status']}；用 `kobs pipe show {r['id']}` 看计划，`kobs pipe approve {r['id']}` 执行")
        return 0

    print("未知动作")
    return 1


def _prompt_new_password() -> str:
    while True:
        p1 = getpass.getpass("新口令：")
        p2 = getpass.getpass("再输一次：")
        if p1 != p2:
            print("两次不一致")
            continue
        if len(p1) < 8:
            print("至少 8 位")
            continue
        return p1


# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="kobs", description="kObsidian 命令行")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="生成配置并初始化数据库")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("serve", help="启动 HTTP 服务与管理界面")
    sp.add_argument("--host")
    sp.add_argument("--port", type=int)
    sp.add_argument("--no-scheduler", action="store_true", help="不启动内置后台任务")
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("daemon", help="仅启动后台守护（索引/同步/维护/AI）")
    sp.set_defaults(func=cmd_daemon)

    sp = sub.add_parser("vault", help="Vault 管理")
    sp.add_argument("action", choices=["list", "ls", "path"])
    sp.add_argument("id", nargs="?")
    sp.set_defaults(func=cmd_vault)

    sp = sub.add_parser("index", help="重建索引")
    sp.add_argument("--vault")
    sp.add_argument("--full", action="store_true")
    sp.set_defaults(func=cmd_index)

    sp = sub.add_parser("sync", help="Git 同步")
    sp.add_argument("--vault")
    sp.add_argument("--message")
    sp.add_argument("--no-commit", action="store_true")
    sp.add_argument("--no-pull", action="store_true")
    sp.add_argument("--no-push", action="store_true")
    sp.set_defaults(func=cmd_sync)

    sp = sub.add_parser("maintain", help="维护巡检")
    sp.add_argument("--vault")
    sp.set_defaults(func=cmd_maintain)

    sp = sub.add_parser("ai", help="AI 元数据处理")
    sp.add_argument("action", choices=["run", "enqueue", "status"])
    sp.add_argument("--limit", type=int, default=5)
    sp.set_defaults(func=cmd_ai)

    sp = sub.add_parser("user", help="用户管理")
    sp.add_argument("action", choices=["list", "add", "passwd", "suspend", "resume", "grant"])
    sp.add_argument("username", nargs="?")
    sp.add_argument("--password")
    sp.add_argument("--role", default="editor")
    sp.add_argument("--display")
    sp.add_argument("--vault")
    sp.add_argument("--path", default="/")
    sp.add_argument("--write", action="store_true")
    sp.add_argument("--no-read", action="store_true")
    sp.add_argument("--note")
    sp.add_argument("--no-force-change", action="store_true")
    sp.set_defaults(func=cmd_user)

    sp = sub.add_parser("token", help="API 密钥管理")
    sp.add_argument("action", choices=["create", "list", "revoke", "rotate", "ensure"])
    sp.add_argument("--user")
    sp.add_argument("--name", default="default")
    sp.add_argument("--id", type=int)
    sp.set_defaults(func=cmd_token)

    sp = sub.add_parser("pipe", help="五节点编排（查看/批准/驳回/重新编排）")
    sp.add_argument("action", choices=["list", "show", "approve", "reject", "run"])
    sp.add_argument("id", nargs="?", type=int)
    sp.add_argument("--status")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--vault")
    sp.add_argument("--path", default="/")
    sp.add_argument("--note")
    sp.set_defaults(func=cmd_pipe)

    sp = sub.add_parser("status", help="概览")
    sp.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args) or 0
    except ServiceError as exc:
        print(f"错误：{exc.message}")
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
