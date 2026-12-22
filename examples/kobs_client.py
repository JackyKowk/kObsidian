"""kObsidian 远程读写客户端（零依赖，只用标准库）。

用法::

    from kobs_client import KobsClient

    kb = KobsClient("http://127.0.0.1:8989", api_key="kobs_xxxxxxxxxxxxxxxxxxxxxxxxxxx")
    print(kb.me()["root"]["vault_id"])          # 我的默认 Vault
    kb.write("轮子.md", "---\\ntags: [草稿]\\n---\\n\\n# 轮子\\n")   # 写入，自动带虚拟根
    print(kb.read("轮子.md")["content"])
    for hit in kb.search("轮子")["results"]:
        print(hit["path"], hit["snippet"][:40])

设计约定（与服务端一致）：
* 所有路径都是**虚拟路径**（如 ``/技术知识/并网.md``），永远不含盘符或本机真实目录。
* ``vault`` 参数可省略，省略时用该 API Key 所属用户的「虚拟根 Vault」。
* 失败统一抛 :class:`KobsError`，带 ``status`` / ``code`` / ``message``，code 取值见 docs/CLIENT_API.md。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class KobsError(Exception):
    """服务端返回的业务错误。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"[{status} {code}] {message}")
        self.status = status
        self.code = code
        self.message = message


class KobsClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 15.0) -> None:
        if not api_key:
            raise ValueError("必须提供 API Key（32 位，形如 kobs_xxxx）")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout
        self._root_vault: str | None = None

    # ------------------------------------------------------------------ #
    # 底层请求
    # ------------------------------------------------------------------ #
    def _request(self, method: str, path: str, *, params: dict | None = None,
                 body: dict | None = None) -> Any:
        url = f"{self.base_url}{path}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None and v != ""}
            if clean:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(clean)
        data = None
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = {}
            raise KobsError(
                exc.code,
                payload.get("code", "http_error"),
                payload.get("error") or payload.get("detail") or exc.reason,
            ) from None
        except urllib.error.URLError as exc:
            raise KobsError(0, "network_error", f"无法连接 {url}：{exc.reason}") from None
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def _vault(self, vault: str | None) -> str:
        if vault:
            return vault
        if self._root_vault is None:
            self._root_vault = self.me()["root"]["vault_id"]
        return self._root_vault

    # ------------------------------------------------------------------ #
    # 身份 / 库
    # ------------------------------------------------------------------ #
    def me(self) -> dict:
        """当前密钥对应身份、权限与默认 Vault。"""
        return self._request("GET", "/api/v1/auth/me")

    def vaults(self) -> list[dict]:
        """我可见的 Vault 列表。"""
        return self._request("GET", "/api/v1/vaults")

    def tree(self, vault: str | None = None, depth: int = 2) -> dict:
        return self._request("GET", f"/api/v1/vaults/{self._vault(vault)}/tree", params={"depth": depth})

    def list_dir(self, path: str = "/", vault: str | None = None) -> dict:
        """列目录，返回 entries[{name,path,type,size,mtime,can_read,can_write}]。"""
        return self._request("GET", f"/api/v1/vaults/{self._vault(vault)}/dir", params={"path": path})

    # ------------------------------------------------------------------ #
    # 读写
    # ------------------------------------------------------------------ #
    def read(self, path: str, vault: str | None = None) -> dict:
        """读单篇。返回 content/name/title/tags/summary/size/mtime/sha1/can_write。"""
        return self._request("GET", f"/api/v1/vaults/{self._vault(vault)}/file", params={"path": path})

    def exists(self, path: str, vault: str | None = None) -> bool:
        try:
            self.read(path, vault)
            return True
        except KobsError as exc:
            if exc.code == "not_found":
                return False
            raise

    def write(self, path: str, content: str, vault: str | None = None, *,
              mode: str = "overwrite") -> dict:
        """写单篇。mode: overwrite（默认，整篇替换） | append（追加到末尾） | create（已存在则报错）。"""
        return self._request(
            "PUT",
            f"/api/v1/vaults/{self._vault(vault)}/file",
            body={"path": path, "content": content, "mode": mode},
        )

    def append(self, path: str, content: str, vault: str | None = None) -> dict:
        return self.write(path, content, vault, mode="append")

    def delete(self, path: str, vault: str | None = None) -> dict:
        return self._request("DELETE", f"/api/v1/vaults/{self._vault(vault)}/file", params={"path": path})

    def move(self, from_path: str, to_path: str, vault: str | None = None) -> dict:
        return self._request(
            "POST",
            f"/api/v1/vaults/{self._vault(vault)}/move",
            body={"from_path": from_path, "to_path": to_path},
        )

    def mkdir(self, path: str, vault: str | None = None) -> dict:
        return self._request("POST", f"/api/v1/vaults/{self._vault(vault)}/mkdir", body={"path": path})

    # ------------------------------------------------------------------ #
    # 检索 / 巡检
    # ------------------------------------------------------------------ #
    def search(self, query: str, *, vault: str | None = None, limit: int = 20) -> dict:
        """全文检索（SQLite FTS5 trigram，支持中文子串；<3 字符自动走 LIKE 兜底）。"""
        return self._request(
            "GET", "/api/v1/search",
            params={"q": query, "vault": vault or "", "limit": limit},
        )

    def issues(self, *, vault: str | None = None, check: str = "", limit: int = 100) -> dict:
        """维护巡检问题（坏链 / 孤儿 / 重复标题 / 元数据缺失）。"""
        return self._request(
            "GET", f"/api/v1/vaults/{self._vault(vault)}/issues",
            params={"check": check, "limit": limit},
        )

    # ------------------------------------------------------------------ #
    # 统一入口：一句自然语言，读直接返回，写/删/移/整理自动进五节点
    # ------------------------------------------------------------------ #
    def task(
        self,
        instruction: str,
        *,
        vault: str | None = None,
        path: str = "",
        target_path: str = "",
        content: str = "",
        mode: str = "overwrite",
    ) -> dict:
        """最小接口：把「要做什么」说清楚就行。

        >>> kb.task("读一下 /技术知识/并网.md")            # type=read，直接给正文
        >>> kb.task("把 /技术知识/并网.md 的验收标准补一条 24 小时",
        ...         content="---\\ntags: [光伏]\\n---\\n\\n# 并网\\n…")  # type=write → 五节点
        """
        body: dict = {"instruction": instruction, "mode": mode}
        if vault:
            body["vault_id"] = vault
        if path:
            body["path"] = path
        if target_path:
            body["target_path"] = target_path
        if content:
            body["content"] = content
        return self._request("POST", "/api/v1/task", body=body)

    def task_get(self, task_id: int) -> dict:
        """看任务进度：status + 五节点摘要（nodes）+ 完整 pipeline。"""
        return self._request("GET", f"/api/v1/task/{task_id}").get("task", {})

    def tasks(self, *, status: str = "", limit: int = 20) -> list[dict]:
        """我的任务列表（管理员可见全部）。"""
        return self._request(
            "GET", "/api/v1/tasks", params={"status": status, "limit": limit}
        ).get("tasks", [])

    def task_wait(self, task_id: int, *, timeout: float = 60.0, interval: float = 2.0) -> dict:
        """轮询直到不再 waiting_human/running。

        status=approved|auto_approved 表示内容已落盘；rejected 表示被人工驳回（可能已回滚）。
        """
        import time as _time

        deadline = _time.time() + timeout
        while True:
            req = self.task_get(task_id)
            if req.get("status") not in ("waiting_human", "running"):
                return req
            if _time.time() >= deadline:
                return req
            _time.sleep(interval)

    def reorganize(self, path: str = "/", *, vault: str | None = None, note: str = "") -> dict:
        """发起一次「重新编排」：出移动/去重/补标签计划，转人工确认后执行。"""
        instruction = f"重新编排 {path} 目录" + (f"：{note}" if note else "")
        return self.task(instruction, vault=vault, path=path)

    # ------------------------------------------------------------------ #
    # 上层调度（统一工具调用，与 MCP 同一套权限）
    # ------------------------------------------------------------------ #
    def manifest(self) -> dict:
        """服务自描述：端点、鉴权、能力开关、工具 schema、事件规范。"""
        return self._request("GET", "/api/v1/agent/manifest")

    def invoke(self, tool: str, arguments: dict | None = None, vault: str | None = None) -> dict:
        """调用一个工具（工具名与 MCP 完全一致，如 read_note / write_note / search）。"""
        return self._request(
            "POST", "/api/v1/agent/invoke",
            body={"tool": tool, "arguments": arguments or {}, "vault": vault or ""},
        )


if __name__ == "__main__":
    import os
    import sys

    base = os.environ.get("KOBS_BASE_URL", "http://127.0.0.1:8989")
    key = os.environ.get("KOBS_API_KEY", "")
    if not key:
        sys.exit("用法：KOBS_API_KEY=<32位密钥> python kobs_client.py")
    kb = KobsClient(base, key)
    print("身份：", kb.me()["principal"])
    print("默认库：", kb.me()["root"])
    for e in kb.list_dir("/")["entries"]:
        print(f"  {e['type']:4} {e['path']}  write={e['can_write']}")
