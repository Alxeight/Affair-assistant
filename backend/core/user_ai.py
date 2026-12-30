"""租户级 AI 凭证：把「用户自己的 Key」叠加到全局 settings 上（v1.0）。

为什么造 settings 副本，而不是在每个调用点传 key：
    会议室整条链路（编排器 / 上下文拼装 / Provider 工厂 / 成本核算 / 预算）
    全部读 settings.ai_*。分散改必然漏改，而且新人加代码时还会再漏一次。
    这里统一造一个"用户视角的 settings"，下游一个字都不用动。

三种模式（users.ai_key_mode）：
    off     没配 Key —— 该用户的会议室不开启，AI 一律本地模拟
    server  加密存库，任何设备登录都能用（服务器解密后代为该用户调用）
    local   加密存库，但只在回环/本机访问时启用 —— 手机连远程服务器时读不到，
            等同于"只在这台机器上用"

安全边界：
    明文 Key 只在内存里活一次请求的时长，落库一律 AES-256-GCM（core.tenant）。
    解密失败（换了主密钥、库被搬走）返回空串，该用户退回模拟模式，绝不让 500。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import tenant


@dataclass(frozen=True)
class AiProfile:
    """一个用户的 AI 能力快照。api_key 是明文，别往日志和响应里放。"""

    mode: str = "off"
    base_url: str = ""
    api_key: str = ""
    model_name: str = ""
    status: str = "unset"
    key_hint: str = ""

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    @property
    def broken(self) -> bool:
        """配了模式但解不出 Key —— 通常是主密钥换了，需要用户重新填。"""
        return self.mode != "off" and not self.api_key

    def usable(self, *, from_local: bool) -> bool:
        if not self.api_key:
            return False
        if self.mode == "server":
            return True
        if self.mode == "local":
            return from_local
        return False

    def view(self) -> dict[str, Any]:
        """对外视图（脱敏）。"""
        return {
            "mode": self.mode,
            "status": "broken" if self.broken else self.status,
            "has_key": self.has_key,
            "key_masked": self.key_hint,
            "base_url": self.base_url,
            "model_name": self.model_name,
            "usable": self.usable(from_local=True),
        }


EMPTY = AiProfile()


def profile_of(user: Any, *, master: str) -> AiProfile:
    """从 users 行还原 AI 凭证。user 为空（本地身份）时返回空档案。"""
    if user is None:
        return EMPTY
    mode = getattr(user, "ai_key_mode", "off") or "off"
    if mode == "off":
        return AiProfile(mode="off", status="unset")
    try:
        plain = tenant.decrypt_secret(getattr(user, "ai_key_cipher", "") or "", master=master)
    except ValueError:
        # 主密钥没配（部署漏了一步）：按"解不开"处理，让用户重新填而不是 500
        plain = ""
    return AiProfile(
        mode=mode,
        base_url=getattr(user, "ai_base_url", "") or "",
        api_key=plain,
        model_name=getattr(user, "ai_model_name", "") or "",
        status=getattr(user, "ai_key_status", "unset") or "unset",
        key_hint=tenant.mask_secret(plain) if plain else "",
    )


def bearing(settings: Any, profile: AiProfile, *, from_local: bool):
    """返回用户视角的 settings 副本；不适用时原样返回全局对象。

    副本只覆盖三个字段，其余（预算、费率、超时、降级阈值）继承全局，
    这样运维调一次全局参数就能对所有用户生效。
    """
    if not profile.usable(from_local=from_local):
        return settings
    updates: dict[str, Any] = {"ai_api_key": profile.api_key}
    if profile.base_url:
        updates["ai_base_url"] = profile.base_url
    if profile.model_name:
        updates["ai_model_name"] = profile.model_name
    return settings.model_copy(update=updates)


def meeting_state(
    settings: Any,
    profile: AiProfile,
    *,
    from_local: bool,
    is_local_owner: bool,
    require_key: bool = True,
) -> tuple[bool, str]:
    """该用户此刻能不能开会议室 / 用真 AI。返回 (是否开启, 原因码)。

    原因码用于前端给话术：
        ok               正常
        no_user_key      没配 API-KEY
        local_only       仅本机模式的 Key，远程设备用不了
        key_broken       Key 解不开（换过主密钥）需重填
        server_no_key    没配用户 Key，且服务器也没配全局 Key
    """
    if not require_key:
        # 关闭强校验：回落全局配置（自建单机部署的省事模式）
        if is_local_owner:
            return True, "ok"
        if profile.usable(from_local=from_local):
            return True, "ok"
        if (settings.ai_base_url or "").strip() and (settings.ai_api_key or "").strip():
            return True, "ok"
        return False, "server_no_key"

    if is_local_owner:
        # 本机本地身份：回环访问、无需登录，配置的是服务器自己的 Key
        return True, "ok"

    if profile.mode == "off":
        return False, "no_user_key"
    if profile.broken:
        return False, "key_broken"
    if profile.mode == "local" and not from_local:
        return False, "local_only"
    return True, "ok"


MESSAGES: dict[str, str] = {
    "ok": "",
    "no_user_key": "会议室未开启：请先在「我的 → AI 设置」里填写你的 API-KEY",
    "local_only": "当前 Key 设为「仅本机」，请在服务器本机操作，或改为「服务器托管」",
    "key_broken": "API-KEY 已失效（服务器主密钥变更），请重新填写",
    "server_no_key": "AI 未开启：服务器没有配置全局 Key，用户也没有配置自己的 Key",
}


def message_for(reason: str) -> str:
    return MESSAGES.get(reason, "")


# ---------------------------------------------------------------- 探活
async def probe(
    *, base_url: str, api_key: str, model_name: str = "", timeout: float = 12.0
) -> tuple[bool, str, str]:
    """真发一次最小请求验证 Key。返回 (是否可用, 状态码, 人话说明)。

    为什么不只查 GET /models：不少中转站禁了 /models 但 /chat/completions 正常，
    而我们在意的恰恰是"能不能真的聊起来"。max_tokens=1 成本可忽略。
    """
    import httpx

    base = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    if not key:
        return False, "no_key", "没有填写 API-KEY"
    if not base:
        return False, "no_endpoint", "没有填写接口地址（如 https://api.deepseek.com/v1）"

    payload = {
        "model": (model_name or "").strip() or "deepseek-chat",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{base}/chat/completions", json=payload, headers=headers)
    except httpx.HTTPError as exc:
        return False, "network", f"连不上接口地址：{exc.__class__.__name__}"

    if resp.status_code < 400:
        return True, "ok", "连接正常，AI 已就绪"
    if resp.status_code in (401, 403):
        return False, "invalid_key", "API-KEY 无效或无权限（401/403）"
    if resp.status_code == 404:
        return False, "bad_endpoint", "接口地址不对：找不到 /chat/completions（404）"
    if resp.status_code == 429:
        # 限流说明 Key 本身是有效的，只是额度紧张
        return True, "rate_limited", "Key 有效，但当前被限流或额度不足（429）"
    detail = ""
    try:
        body = resp.json()
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            detail = str(err.get("message") or "")[:120]
        elif isinstance(err, str):
            detail = err[:120]
    except ValueError:
        detail = (resp.text or "")[:120]
    return False, f"http_{resp.status_code}", f"接口返回 {resp.status_code}：{detail or '未知错误'}"
