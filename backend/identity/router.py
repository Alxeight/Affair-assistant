"""身份与用户相关 REST 端点（v1.0）。

路由分两类：
- `/api/v1/auth/*`：注册与登录，**免鉴权**（注册凭邀请码，登录自己校验凭证）
- `/api/v1/admin/*`：用户与邀请码管理，仅管理员

为什么注册要免鉴权：
    注册的人手上还没有访问码。把它放进鉴权中间件，等于要求"先有钥匙才能拿到钥匙"。
    安全性由邀请码承担 —— 没有有效码，注册接口什么也做不了。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from pydantic import BaseModel, Field

from core import auth, tenant, user_ai

AUTH_OPEN_PATHS = ("/api/v1/auth/register", "/api/v1/auth/login", "/api/v1/auth/ping")


class RegisterBody(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    invite_code: str = Field(min_length=1, max_length=40)


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    access_token: str = Field(min_length=8, max_length=80)


class InviteCreateBody(BaseModel):
    kind: str = "user"
    count: int = 5
    note: str = ""
    ttl_days: int = tenant.INVITE_TTL_DAYS


class AiKeyBody(BaseModel):
    api_key: str = Field(min_length=8, max_length=400)
    mode: str = "server"          # server = 服务器托管；local = 仅本机
    base_url: str = ""
    model_name: str = ""


def register_identity_routes(app: FastAPI, container) -> None:
    from .service import IdentityError, IdentityService

    def _svc(session) -> IdentityService:
        return IdentityService(session, clock=container.clock, settings=container.settings)

    def _principal(request: Request) -> auth.Principal | None:
        return getattr(request.state, "principal", None)

    def _fail(exc: IdentityError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status,
            content={"ok": False, "error": exc.message, "code": exc.code},
        )

    # ================================================================ 免鉴权
    @app.get("/api/v1/auth/ping")
    async def auth_ping() -> dict[str, Any]:
        """客户端"这个地址通不通"的探针：返回服务名与是否需要注册。"""
        async with container.database.session() as session:
            humans = await _svc(session).count_humans()
        return {
            "ok": True,
            "service": container.settings.app_name,
            "version": container.settings.app_version,
            "needs_setup": humans == 0,
            "first_user_is_admin": humans == 0,
        }

    @app.post("/api/v1/auth/register")
    async def auth_register(body: RegisterBody) -> Any:
        async with container.database.session() as session:
            try:
                user, token = await _svc(session).register(
                    username=body.username, invite_code=body.invite_code
                )
            except IdentityError as exc:
                return _fail(exc)
            return {
                "ok": True,
                # 明文访问码只在这里出现一次；服务端只留 sha256
                "access_token": token,
                "user": tenant.user_brief(user),
                "notice": "访问码只显示这一次，请立刻保存。丢了只能用管理员重置。",
            }

    @app.post("/api/v1/auth/login")
    async def auth_login(body: LoginBody) -> Any:
        async with container.database.session() as session:
            try:
                user = await _svc(session).login(
                    username=body.username, access_token=body.access_token
                )
            except IdentityError as exc:
                return _fail(exc)
            return {"ok": True, "user": tenant.user_brief(user)}

    # ================================================================ 需登录
    @app.get("/api/v1/auth/me")
    async def auth_me(request: Request) -> Any:
        principal = _principal(request)
        if principal is None or not principal.user_id:
            return {"ok": False, "error": "未登录", "code": "UNAUTHORIZED"}
        async with container.database.session() as session:
            me = await session.get(tenant.User, principal.user_id)
            if me is None:
                # 本地身份（LOCAL_OWNER）没有 users 记录，返回合成视图
                return {
                    "ok": True,
                    "user": {
                        "id": principal.user_id,
                        "username": principal.username or "local",
                        "kind": "human",
                        "role": principal.role,
                        "is_local": True,
                    },
                    "ai": {"mode": "off", "has_key": False, "meeting_enabled": True, "reason": "ok"},
                }
            profile = await _svc(session).ai_profile(me)
            enabled, reason = user_ai.meeting_state(
                container.settings, profile,
                from_local=principal.from_local,
                is_local_owner=False,
                require_key=container.settings.meeting_require_user_key,
            )
            return {
                "ok": True,
                "user": tenant.user_brief(me),
                "ai": {
                    **profile.view(),
                    "meeting_enabled": enabled,
                    "reason": reason,
                    "message": user_ai.message_for(reason),
                },
            }

    @app.post("/api/v1/auth/rotate")
    async def auth_rotate(request: Request) -> Any:
        principal = _principal(request)
        if principal is None or not principal.user_id:
            return {"ok": False, "error": "未登录", "code": "UNAUTHORIZED"}
        async with container.database.session() as session:
            svc = _svc(session)
            user = await session.get(tenant.User, principal.user_id)
            if user is None:
                return {"ok": False, "error": "本地身份不支持轮换访问码", "code": "LOCAL_IDENTITY"}
            token = await svc.rotate_token(user)
        return {
            "ok": True,
            "access_token": token,
            "notice": "旧访问码已失效，新码只显示这一次。",
        }

    # ================================================================ 用户级 AI Key
    async def _current_user(request: Request, session):
        principal = _principal(request)
        if principal is None or not principal.user_id:
            return None, principal
        return await session.get(tenant.User, principal.user_id), principal

    @app.get("/api/v1/auth/ai-key")
    async def ai_key_get(request: Request) -> Any:
        principal = _principal(request)
        if principal is None:
            return {"ok": False, "error": "未登录", "code": "UNAUTHORIZED"}
        async with container.database.session() as session:
            user, principal = await _current_user(request, session)
            if user is None:
                # 本地免登录身份：用的是服务器自己的 Key，没有"用户级配置"
                return {
                    "ok": True,
                    "local_identity": True,
                    "profile": {"mode": "off", "status": "local", "has_key": False},
                    "meeting_enabled": True,
                    "meeting_reason": "ok",
                    "message": "",
                }
            profile = await _svc(session).ai_profile(user)
            enabled, reason = user_ai.meeting_state(
                container.settings, profile,
                from_local=principal.from_local,
                is_local_owner=False,
                require_key=container.settings.meeting_require_user_key,
            )
            return {
                "ok": True,
                "local_identity": False,
                "profile": profile.view(),
                "meeting_enabled": enabled,
                "meeting_reason": reason,
                "message": user_ai.message_for(reason),
                "defaults": {
                    "base_url": container.settings.ai_base_url,
                    "model_name": container.settings.ai_model_name,
                },
            }

    @app.put("/api/v1/auth/ai-key")
    async def ai_key_save(body: AiKeyBody, request: Request) -> Any:
        async with container.database.session() as session:
            user, principal = await _current_user(request, session)
            if user is None:
                return {"ok": False, "error": "本地身份不支持保存用户级 Key", "code": "LOCAL_IDENTITY"}
            try:
                view = await _svc(session).set_ai_key(
                    user, api_key=body.api_key, mode=body.mode,
                    base_url=body.base_url, model_name=body.model_name,
                )
            except IdentityError as exc:
                return _fail(exc)
        return {"ok": True, "profile": view, "message": view.get("message", "已保存")}

    @app.delete("/api/v1/auth/ai-key")
    async def ai_key_clear(request: Request) -> Any:
        async with container.database.session() as session:
            user, _ = await _current_user(request, session)
            if user is None:
                return {"ok": False, "error": "本地身份没有用户级 Key", "code": "LOCAL_IDENTITY"}
            await _svc(session).clear_ai_key(user)
        return {"ok": True, "profile": {"mode": "off", "status": "unset", "has_key": False}}

    @app.post("/api/v1/auth/ai-key/test")
    async def ai_key_test(request: Request) -> Any:
        async with container.database.session() as session:
            user, _ = await _current_user(request, session)
            if user is None:
                return {"ok": False, "error": "本地身份没有用户级 Key", "code": "LOCAL_IDENTITY"}
            try:
                result = await _svc(session).check_ai_key(user)
            except IdentityError as exc:
                return _fail(exc)
        return result

    # ================================================================ 管理员
    def _require_admin(request: Request):
        principal = _principal(request)
        if principal is None:
            return None, ({"ok": False, "error": "未登录", "code": "UNAUTHORIZED"}, 401)
        if principal.role not in (auth.ROLE_ADMIN, auth.ROLE_LOCAL):
            return None, ({"ok": False, "error": "仅管理员可操作", "code": "FORBIDDEN"}, 403)
        return principal, None

    @app.get("/api/v1/admin/users")
    async def admin_users(request: Request, kind: str = "") -> Any:
        _, err = _require_admin(request)
        if err:
            return err[0]
        async with container.database.session() as session:
            rows = await _svc(session).list_users(kind=kind)
        return {"ok": True, "items": [tenant.user_brief(u) for u in rows], "total": len(rows)}

    @app.post("/api/v1/admin/users/{user_id}/disable")
    async def admin_disable(user_id: str, request: Request, disabled: bool = True) -> Any:
        _, err = _require_admin(request)
        if err:
            return err[0]
        async with container.database.session() as session:
            try:
                user = await _svc(session).set_disabled(user_id, disabled)
            except IdentityError as exc:
                return _fail(exc)
        return {"ok": True, "user": tenant.user_brief(user)}

    @app.post("/api/v1/admin/users/{user_id}/rotate")
    async def admin_rotate(user_id: str, request: Request) -> Any:
        _, err = _require_admin(request)
        if err:
            return err[0]
        async with container.database.session() as session:
            user = await session.get(tenant.User, user_id)
            if user is None:
                return {"ok": False, "error": "用户不存在", "code": "NOT_FOUND"}
            token = await _svc(session).rotate_token(user)
        return {"ok": True, "access_token": token, "notice": "请把新访问码交给该用户，只显示这一次。"}

    @app.get("/api/v1/admin/invites")
    async def admin_invites(request: Request, only_unused: bool = True, limit: int = 50) -> Any:
        _, err = _require_admin(request)
        if err:
            return err[0]
        async with container.database.session() as session:
            rows = await _svc(session).list_invites(only_unused=only_unused, limit=limit)
        return {
            "ok": True,
            "items": [
                {
                    "code": tenant.format_invite_code(r.code),
                    "kind": r.kind,
                    "note": r.note,
                    "created_at": r.created_at,
                    "expires_at": r.expires_at,
                    "used_by": r.used_by,
                    "used_at": r.used_at,
                }
                for r in rows
            ],
            "total": len(rows),
        }

    @app.post("/api/v1/admin/invites")
    async def admin_invite_create(body: InviteCreateBody, request: Request) -> Any:
        _, err = _require_admin(request)
        if err:
            return err[0]
        async with container.database.session() as session:
            try:
                rows = await _svc(session).create_invites(
                    kind=body.kind, count=body.count, note=body.note, ttl_days=body.ttl_days
                )
            except IdentityError as exc:
                return _fail(exc)
        return {
            "ok": True,
            "items": [
                {"code": tenant.format_invite_code(r.code), "kind": r.kind, "expires_at": r.expires_at}
                for r in rows
            ],
        }
