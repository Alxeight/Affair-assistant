"""运维台独立登录（v1.0）。

为什么不复用用户访问码
----------------------
运维台能看**所有人**的数据：别人的事务、每个 agent 调了什么、每个用户花了
多少 token。这是"服务器主人"才该有的视野，不能因为某个用户注册成功了就自动
获得。所以它是第二把钥匙，和用户身份完全分开。

为什么不落库
------------
密码只有 scrypt 摘要在 .env 里（scripts.gen_secrets 生成，只打印一次）。
会话是无状态签名令牌，进程重启即失效 —— 运维台本来就不该有长期登录态。
这样做还有个副作用：换密码 = 所有已开的运维页立刻掉线，正好是要的效果。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

from core import tenant

# 同一 IP 的失败计数：{ip: [时间戳...]}
_FAILS: dict[str, list[float]] = {}
FAIL_WINDOW_SEC = 600.0
FAIL_LIMIT = 8


def _key(settings: Any) -> bytes:
    """签名密钥：scrypt 摘要本身已经足够随机，直接当 HMAC key 用。"""
    raw = (getattr(settings, "ops_password_hash", "") or "").encode("utf-8")
    return hashlib.sha256(raw).digest()


def password_set(settings: Any) -> bool:
    return bool((getattr(settings, "ops_password_hash", "") or "").strip())


def _blocked(ip: str) -> bool:
    now = time.time()
    hits = [t for t in _FAILS.get(ip, []) if now - t < FAIL_WINDOW_SEC]
    _FAILS[ip] = hits
    return len(hits) >= FAIL_LIMIT


def _record_fail(ip: str) -> None:
    _FAILS.setdefault(ip, []).append(time.time())


def _reset(ip: str) -> None:
    _FAILS.pop(ip, None)


def make_token(settings: Any, *, ttl_minutes: int | None = None) -> str:
    ttl = int(ttl_minutes or getattr(settings, "ops_session_ttl_minutes", 120) or 120)
    exp = int(time.time()) + ttl * 60
    sig = hmac.new(_key(settings), str(exp).encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{exp}.{sig}"


def verify_token(settings: Any, token: str | None) -> bool:
    if not token or "." not in token:
        return False
    raw_exp, _, sig = token.partition(".")
    try:
        exp = int(raw_exp)
    except ValueError:
        return False
    if exp < time.time():
        return False
    want = hmac.new(_key(settings), raw_exp.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(want, sig)


def login(settings: Any, password: str, *, client_ip: str = "") -> tuple[bool, str, str]:
    """返回 (成功, 令牌或错误码, 人话说明)。"""
    if not password_set(settings):
        return False, "OPS_NOT_CONFIGURED", (
            "运维台密码还没设置。在服务器上执行 python3 -m scripts.gen_secrets 生成。"
        )
    if _blocked(client_ip):
        return False, "TOO_MANY_TRIES", "尝试次数过多，请 10 分钟后再试"
    if not tenant.verify_password((password or "").strip(), settings.ops_password_hash):
        _record_fail(client_ip)
        return False, "BAD_PASSWORD", "密码不正确"
    _reset(client_ip)
    return True, make_token(settings), "ok"
