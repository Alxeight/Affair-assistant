"""当前请求的租户上下文（v1.0）。

为什么用 contextvar 而不是给每个路由加参数：
    会议室和笔记有 30 多个 REST 端点。如果每个都加 `request: Request` 再取
    principal，会有两个后果：一是改动面巨大且极易漏掉某一个（漏了就串号），
    二是业务代码里到处是"从 HTTP 层拿身份"的耦合。这里用与 trace_id 同款的
    contextvar，中间件进入时绑定、退出时清除，Service 构造时自动取到。

一个必须知道的例外：
    SSE（`/meeting/rooms/{id}/send`）的响应体是在中间件返回**之后**才被迭代的，
    那时 contextvar 已经被 reset。所以那一个端点必须显式把 owner_id 传进去，
    不能依赖隐式上下文。这类"流式响应脱离请求生命周期"的坑，只有显式传参能根治。
"""

from __future__ import annotations

from contextvars import ContextVar, Token

_current_user: ContextVar[str] = ContextVar("current_user_id", default="")
_current_kind: ContextVar[str] = ContextVar("current_user_kind", default="")
_fallback_owner: str = ""


def bind(user_id: str, kind: str = "") -> tuple[Token, Token]:
    """进入请求作用域。返回 token，供 reset 用。"""
    return _current_user.set(user_id or ""), _current_kind.set(kind or "")


def reset(tokens: tuple[Token, Token]) -> None:
    user_token, kind_token = tokens
    _current_user.reset(user_token)
    _current_kind.reset(kind_token)


def current_user_id() -> str:
    value = _current_user.get()
    if value:
        return value
    # 回落到"默认租户"：只有单元测试会设置它。
    # 生产环境该值恒为空 —— 于是任何漏 bind 的路径都会在仓储层立刻报
    # TenantContextError，而不是安静地读到空集或别人的数据。
    return _fallback_owner


def current_user_kind() -> str:
    return _current_kind.get()


def is_ai_context() -> bool:
    return _current_kind.get() == "ai"


def set_fallback_owner(owner_id: str) -> None:
    """仅供测试：让不经过 HTTP 中间件的直接调用也有归属。"""
    global _fallback_owner
    _fallback_owner = owner_id or ""
