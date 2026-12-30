"""身份服务：注册、登录、访问码轮换、无主数据认领（v1.0）。

设计约束：
- 邀请码是唯一的注册入口。没有码不能注册，码用过即废。
- 访问码只在注册（或轮换）那一刻以明文出现一次，服务端只留 sha256。
  丢了就重置，找不回来 —— 这是有意的：能找回的凭证说明它被存了明文。
- 第一个注册的人类用户自动成为管理员（负责生成邀请码、看运维台）。
  AI 账号不参与这个判断，否则第一个注册的是 agent 时，人就再也拿不到管理权。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update

from core import ids, tenant, tenant_ctx, timeutil, user_ai
from core.repository import RepositoryError

from .models import InviteCode, User


class IdentityError(Exception):
    def __init__(self, message: str, *, code: str = "IDENTITY_ERROR", status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


# 认领无主数据时按依赖顺序更新（父表在前，便于人工核对）
_OWNED_TABLES = (
    "affairs",
    "subtasks",
    "reminders",
    "tags",
    "affair_tags",
    "notes",
    "note_affair_links",
    "note_tags",
    "rooms",
    "participants",
    "messages",
    "suggestions",
    "ai_usage_logs",
)


class IdentityService:
    def __init__(self, session, *, clock, settings) -> None:
        self.session = session
        self.clock = clock
        self.settings = settings

    # ------------------------------------------------------------ 内部
    def _now(self) -> datetime:
        return self.clock.now_utc()

    def _iso(self, dt: datetime | None = None) -> str:
        return timeutil.to_iso(dt or self._now())

    async def count_humans(self) -> int:
        stmt = select(func.count()).select_from(User).where(User.kind == "human")
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def _username_taken(self, username: str) -> bool:
        stmt = select(func.count()).select_from(User).where(
            func.lower(User.username) == username.lower()
        )
        return int((await self.session.execute(stmt)).scalar() or 0) > 0

    # ------------------------------------------------------------ 注册
    async def register(
        self, *, username: str, invite_code: str, kind_hint: str = ""
    ) -> tuple[User, str]:
        name = (username or "").strip()
        ok, reason = tenant.validate_username(name)
        if not ok:
            raise IdentityError(reason, code="INVALID_USERNAME")

        code = tenant.normalize_invite_code(invite_code)
        if not code:
            raise IdentityError("请填写邀请码", code="INVITE_REQUIRED")

        invite = await self.session.get(InviteCode, code)
        if invite is None:
            raise IdentityError("邀请码不存在", code="INVITE_NOT_FOUND", status=404)
        if invite.used_by:
            raise IdentityError("该邀请码已被使用", code="INVITE_USED", status=409)
        if invite.expires_at < self._iso():
            raise IdentityError("该邀请码已过期", code="INVITE_EXPIRED", status=410)

        if await self._username_taken(name):
            raise IdentityError("用户名已被占用", code="USERNAME_TAKEN", status=409)

        is_first_human = invite.kind == "user" and await self.count_humans() == 0
        role = "admin" if is_first_human else "member"

        plain = tenant.new_access_token()
        now = self._iso()
        user = User(
            id=ids.new_id(),
            username=name,
            kind="ai" if invite.kind == "ai" else "human",
            role=role,
            token_hash=tenant.hash_token(plain),
            token_hint=tenant.token_hint(plain),
            ai_key_mode="off",
            disabled=0,
            created_at=now,
            updated_at=now,
        )
        self.session.add(user)
        await self.session.flush()

        invite.used_by = user.id
        invite.used_at = now

        if is_first_human:
            # 升级前存在的老数据 owner_id 为空串；第一个主人出现时归给他。
            # 放在注册事务内，保证「账号建立」与「数据归属」同时生效，不会出现
            # 账号建好了但数据还在无主状态需要再跑一次脚本的情况。
            await self.claim_orphans(user.id)

        await self.session.commit()
        return user, plain

    async def claim_orphans(self, owner_id: str) -> dict[str, int]:
        """把 owner_id='' 的历史数据划给指定用户。返回每张表的条数。"""
        counts: dict[str, int] = {}
        for name in _OWNED_TABLES:
            table = _table(name)  # 表名来自上方白名单常量，不是外部输入
            result = await self.session.execute(
                update(table).where(table.c.owner_id == "").values(owner_id=owner_id)
            )
            counts[name] = int(result.rowcount or 0)
        return {k: v for k, v in counts.items() if v}

    # ------------------------------------------------------------ 登录 / 轮换
    async def login(self, *, username: str, access_token: str) -> User:
        name = (username or "").strip()
        token = (access_token or "").strip()
        if not name or not token:
            raise IdentityError("用户名和访问码都需要填写", code="CREDENTIALS_REQUIRED")
        user = (
            await self.session.execute(select(User).where(func.lower(User.username) == name.lower()))
        ).scalars().first()
        if user is None or not tenant.token_matches(token, user.token_hash):
            # 不区分「用户不存在」和「码不对」，避免被用来枚举用户名
            raise IdentityError("用户名或访问码不正确", code="BAD_CREDENTIALS", status=401)
        if user.disabled:
            raise IdentityError("该账号已停用", code="USER_DISABLED", status=403)
        user.last_seen_at = self._iso()
        await self.session.commit()
        return user

    async def rotate_token(self, user: User) -> str:
        plain = tenant.new_access_token()
        user.token_hash = tenant.hash_token(plain)
        user.token_hint = tenant.token_hint(plain)
        user.updated_at = self._iso()
        await self.session.commit()
        return plain

    async def touch(self, user: User) -> None:
        """更新最后活跃时间（登录时调用，不在每个请求上写库）。"""
        user.last_seen_at = self._iso()
        await self.session.commit()

    # ------------------------------------------------------------ 用户级 AI Key
    async def ai_profile(self, user: User | None) -> user_ai.AiProfile:
        return user_ai.profile_of(user, master=self._master())

    def _master(self) -> str:
        secret = (getattr(self.settings, "ai_key_secret", "") or "").strip()
        if not secret:
            raise IdentityError(
                "服务器未配置 AI_KEY_SECRET，暂时无法保存用户的 Key。请运维执行 "
                "`python3 -m scripts.gen_secrets` 写入 .env。",
                code="NO_MASTER_KEY",
                status=503,
            )
        return secret

    async def set_ai_key(
        self,
        user: User,
        *,
        api_key: str,
        mode: str = "server",
        base_url: str = "",
        model_name: str = "",
    ) -> dict[str, Any]:
        """保存该用户的 AI 凭证。明文只在本次调用里出现，落库即密文。"""
        mode = (mode or "server").strip().lower()
        if mode not in ("server", "local"):
            raise IdentityError("mode 只能是 server（服务器托管）或 local（仅本机）", code="BAD_MODE")
        key = (api_key or "").strip()
        if not (8 <= len(key) <= 400):
            raise IdentityError("API-KEY 长度不合法（8–400 字符）", code="BAD_API_KEY")
        url = (base_url or "").strip().rstrip("/")
        if url and not url.startswith(("http://", "https://")):
            raise IdentityError("接口地址必须以 http:// 或 https:// 开头", code="BAD_BASE_URL")
        url = url or (getattr(self.settings, "ai_base_url", "") or "").strip()
        model = (model_name or "").strip() or (getattr(self.settings, "ai_model_name", "") or "").strip()

        master = self._master()
        # 先探活再落库：让"填错 Key"在保存那一刻就暴露，而不是等到开会时
        ok, status, detail = True, "unverified", "已保存（未做连通性检测）"
        if getattr(self.settings, "ai_key_verify_url", True):
            ok, status, detail = await user_ai.probe(base_url=url, api_key=key, model_name=model)
            if status == "rate_limited":  # 限流不代表 Key 错，按可用处理
                ok = True

        user.ai_key_mode = mode
        user.ai_key_cipher = tenant.encrypt_secret(key, master=master)
        user.ai_base_url = url
        user.ai_model_name = model
        user.ai_key_status = status
        user.ai_key_checked_at = self._iso()
        user.updated_at = self._iso()
        await self.session.commit()
        profile = user_ai.profile_of(user, master=master)
        view = profile.view()
        view.update({"verify_ok": ok, "message": detail})
        return view

    async def clear_ai_key(self, user: User) -> None:
        user.ai_key_mode = "off"
        user.ai_key_cipher = None
        user.ai_key_status = "unset"
        user.ai_key_checked_at = self._iso()
        user.updated_at = self._iso()
        await self.session.commit()

    async def check_ai_key(self, user: User) -> dict[str, Any]:
        """用已存的 Key 再探一次活，刷新状态。"""
        master = self._master()
        profile = user_ai.profile_of(user, master=master)
        if not profile.has_key:
            return {"ok": False, "status": "no_key", "message": "还没有保存 API-KEY"}
        ok, status, detail = await user_ai.probe(
            base_url=profile.base_url or getattr(self.settings, "ai_base_url", ""),
            api_key=profile.api_key,
            model_name=profile.model_name or getattr(self.settings, "ai_model_name", ""),
        )
        user.ai_key_status = status
        user.ai_key_checked_at = self._iso()
        await self.session.commit()
        return {"ok": ok, "status": status, "message": detail}

    # ------------------------------------------------------------ 管理
    async def list_users(self, *, kind: str = "") -> list[User]:
        stmt = select(User).order_by(User.created_at.asc())
        if kind:
            stmt = stmt.where(User.kind == kind)
        return list((await self.session.execute(stmt)).scalars().all())

    async def set_disabled(self, user_id: str, disabled: bool) -> User:
        user = await self.session.get(User, user_id)
        if user is None:
            raise IdentityError("用户不存在", code="NOT_FOUND", status=404)
        user.disabled = 1 if disabled else 0
        user.updated_at = self._iso()
        await self.session.commit()
        return user

    # ------------------------------------------------------------ 邀请码
    async def create_invites(
        self, *, kind: str = "user", count: int = 5, note: str = "", ttl_days: int = tenant.INVITE_TTL_DAYS
    ) -> list[InviteCode]:
        if kind not in tenant.INVITE_KINDS:
            raise IdentityError(f"kind 只能是 {'/'.join(tenant.INVITE_KINDS)}")
        count = max(1, min(int(count), 20))
        now = self._now()
        rows: list[InviteCode] = []
        for _ in range(count):
            code = tenant.new_invite_code()
            while await self.session.get(InviteCode, code) is not None:  # 碰撞概率 2^-80，仍然查一次
                code = tenant.new_invite_code()
            row = InviteCode(
                code=code,
                kind=kind,
                note=note,
                created_at=self._iso(now),
                expires_at=self._iso(now + timedelta(days=max(1, ttl_days))),
            )
            self.session.add(row)
            rows.append(row)
        await self.session.commit()
        return rows

    async def list_invites(self, *, only_unused: bool = True, limit: int = 50) -> list[InviteCode]:
        stmt = select(InviteCode).order_by(InviteCode.created_at.desc()).limit(limit)
        if only_unused:
            stmt = stmt.where(InviteCode.used_by.is_(None))
        return list((await self.session.execute(stmt)).scalars().all())


def _table(name: str) -> Any:
    """按白名单表名取 Table 对象（延迟导入，避免循环依赖）。"""
    from core.db import Base

    table = Base.metadata.tables.get(name)
    if table is None:  # pragma: no cover - 表名写错才会走到
        raise RepositoryError(f"未知表：{name}")
    return table
