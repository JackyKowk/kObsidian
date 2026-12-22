"""口令哈希、令牌、签名会话、虚拟路径沙箱。

设计原则：
* 只依赖标准库（hmac/hashlib/secrets），不引入 bcrypt 等编译依赖。
* 所有对外路径均为**虚拟路径** ``/技术知识/xxx.md``，由本模块映射到真实文件系统，
  且必须落在 Vault 根目录内（防 ``..``、防绝对路径、防符号链接逃逸）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import posixpath
import re
import secrets
import string
import time
from pathlib import Path

PBKDF2_ITER = 240_000
_HASH_PREFIX = "pbkdf2_sha256"


# --------------------------------------------------------------------------- #
# 口令
# --------------------------------------------------------------------------- #
def hash_password(password: str, *, iterations: int = PBKDF2_ITER) -> str:
    if not password:
        raise ValueError("口令不能为空")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "$".join(
        [
            _HASH_PREFIX,
            str(iterations),
            base64.b64encode(salt).decode(),
            base64.b64encode(dk).decode(),
        ]
    )


def verify_password(password: str, stored: str) -> bool:
    if not password or not stored:
        return False
    try:
        algo, iters, salt_b64, hash_b64 = stored.split("$")
        if algo != _HASH_PREFIX:
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iters))
        return hmac.compare_digest(dk, expected)
    except (ValueError, TypeError):
        return False


def password_strength_error(password: str) -> str | None:
    if len(password or "") < 8:
        return "口令至少 8 位"
    if password.isdigit() or password.isalpha():
        return "口令需同时包含字母和数字"
    return None


# --------------------------------------------------------------------------- #
# API 令牌
# --------------------------------------------------------------------------- #
API_KEY_LEN = 32
_KEY_ALPHABET = string.ascii_letters + string.digits  # 62 个字符，便于人工抄录/粘贴


def new_api_token(prefix_root: str = "kobs_") -> tuple[str, str, str]:
    """生成固定 32 位的 API Key，返回 (明文, 掩码展示串, 哈希)。明文只出现一次。

    形态：``kobs_`` + 27 位大小写字母数字，总长恒为 32；熵约 160 bit，
    足够抗暴力猜测，同时方便用户在第三方工具里配置（定长、无特殊符号）。
    """
    body_len = max(8, API_KEY_LEN - len(prefix_root))
    body = "".join(secrets.choice(_KEY_ALPHABET) for _ in range(body_len))
    plain = f"{prefix_root}{body}"
    shown = f"{prefix_root}{body[:6]}…{body[-4:]}"
    return plain, shown, hash_token(plain)


def hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 会话签名（无状态 cookie）
# --------------------------------------------------------------------------- #
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def sign_session(payload: dict, secret: bytes, ttl_seconds: int) -> str:
    body = dict(payload)
    body["exp"] = int(time.time()) + int(ttl_seconds)
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(secret, raw, hashlib.sha256).digest()
    return f"{_b64e(raw)}.{_b64e(sig)}"


def verify_session(token: str, secret: bytes) -> dict | None:
    if not token or "." not in token:
        return None
    try:
        raw_b64, sig_b64 = token.rsplit(".", 1)
        raw = _b64d(raw_b64)
        sig = _b64d(sig_b64)
        expect = hmac.new(secret, raw, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expect):
            return None
        payload = json.loads(raw)
        if int(payload.get("exp", 0)) < time.time():
            return None
        return payload
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


# --------------------------------------------------------------------------- #
# 虚拟路径
# --------------------------------------------------------------------------- #
class PathEscapeError(ValueError):
    """虚拟路径越界。"""


def norm_vpath(path: str | None) -> str:
    """归一化为 ``/a/b/c.md``；拒绝 ``..``、盘符与非法字符。"""
    if path is None:
        return "/"
    p = str(path).replace("\\", "/").strip()
    if "\x00" in p:
        raise PathEscapeError("路径含非法字符")
    if len(p) > 1 and p[1] == ":":
        raise PathEscapeError("不允许使用本机绝对路径")
    if re.search(r"^[A-Za-z]:", p):
        raise PathEscapeError("不允许使用本机绝对路径")
    p = p.lstrip("/")
    if any(seg == ".." for seg in p.split("/")):
        raise PathEscapeError("路径越界（不允许 ..）")
    norm = posixpath.normpath("/" + p) if p else "/"
    if norm.startswith("/..") or "/../" in norm:
        raise PathEscapeError("路径越界")
    return norm


def join_vpath(*parts: str) -> str:
    joined = "/".join(str(x).strip("/") for x in parts if x not in (None, ""))
    return norm_vpath("/" + joined)


def is_under(vpath: str, prefix: str) -> bool:
    """vpath 是否位于 prefix 之下（含 prefix 本身）。"""
    v = norm_vpath(vpath)
    p = norm_vpath(prefix)
    if p == "/":
        return True
    return v == p or v.startswith(p.rstrip("/") + "/")


def parent_vpath(vpath: str) -> str:
    v = norm_vpath(vpath)
    if v == "/":
        return "/"
    return norm_vpath(posixpath.dirname(v))


def vpath_parts(vpath: str) -> list[str]:
    v = norm_vpath(vpath)
    return [x for x in v.split("/") if x]


def vpath_to_fs(root: Path, vpath: str) -> Path:
    """虚拟路径 -> 真实路径，并做逃逸校验。"""
    v = norm_vpath(vpath)
    root_real = Path(os.path.realpath(root))
    rel = v.lstrip("/")
    target = Path(os.path.realpath(root_real / rel)) if rel else root_real
    try:
        target.relative_to(root_real)
    except ValueError as exc:  # pragma: no cover - 防御性
        raise PathEscapeError("路径越界") from exc
    return target


def fs_to_vpath(root: Path, fs_path: Path) -> str:
    root_real = Path(os.path.realpath(root))
    rel = Path(os.path.realpath(fs_path)).relative_to(root_real)
    rel_posix = rel.as_posix()
    return "/" if rel_posix in ("", ".") else "/" + rel_posix
