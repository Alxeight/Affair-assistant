"""身份解析（v1.0 多租户）。

与旧版的根本区别：
    旧版有两把全局钥匙（API_TOKEN / AGENT_TOKEN），写在 .env 里，所有人共用。
    多用户之后"一把钥匙 = 一个用户"，钥匙存在 users 表里（只存 sha256），
    每次请求按哈希反查用户，再用这个用户 id 做数据隔离。

三条规则：
    ① 带 Bearer token → 查 users.token_hash，命中即该用户；停用则 403；
    ② 不带 token 且来自回环地址 → 本地开发身份（owner 为固定的 LOCAL_OWNER_ID）；
    ③ 其余一律 401。

为什么本地模式要单独留一个固定 owner 而不是"不过滤"：
    "不过滤"意味着本机跑的任何脚本都能读到全部用户数据。固定 owner 让本地
    开发与线上走完全相同的隔离路径，测试也才有意义。
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

ROLE_HUMAN = "human"
ROLE_AGENT = "agent"
ROLE_ADMIN = "admin"
ROLE_LOCAL = "local"

LOCAL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})

# 本地开发身份的固定归属（26 位，与 ULID 同宽，避免列长不一致）
LOCAL_OWNER_ID = "01LOCAL0000000000000000000"

# agent 额外硬禁的工具前缀（网关的 allowed_actors / forbid_ai_hard 已经覆盖，
# 这里是第二道闸：即使有人把工具权限放宽，也不会顺手放开整库操作）
AGENT_FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "system.",
    "ops.import.",
    "ops.backup.",
    "ops.export.",
)


class AuthError(Exception):
    def __init__(self, message: str, *, status: int = 401) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class Principal:
    role: str
    actor_type: str
    actor_id: str
    user_id: str = ""
    user_kind: str = ""
    username: str = ""
    # 来源地址：判断「仅本机模式」的 AI Key 能否生效靠它
    client_host: str = ""

    @property
    def from_local(self) -> bool:
        """请求是否来自本机/回环。仅本机模式的 Key 只在这里生效。"""
        return (self.client_host or "") in LOCAL_HOSTS

    @property
    def is_local_owner(self) -> bool:
        """免登录的本地身份（本机调试/测试台）。"""
        return self.role == ROLE_LOCAL

    @property
    def is_human(self) -> bool:
        return self.role in (ROLE_HUMAN, ROLE_ADMIN, ROLE_LOCAL)

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def is_ai(self) -> bool:
        return self.role == ROLE_AGENT

    def to_actor(self):
        from gateway.schemas import Actor

        return Actor(type=self.actor_type, id=self.actor_id)

    def to_dict(self) -> dict[str, str]:
        return {
            "role": self.role,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "username": self.username,
        }


def _extract_bearer(header: str | None) -> str:
    if not header:
        return ""
    parts = header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return ""
    return parts[1].strip()


def _principal_of(user, client_host: str = "") -> Principal:
    from . import tenant

    if user.kind == "ai":
        return Principal(
            role=ROLE_AGENT,
            actor_type="ai",
            actor_id=user.id,
            user_id=user.id,
            user_kind="ai",
            username=user.username,
            client_host=client_host,
        )
    role = ROLE_ADMIN if user.role == "admin" else ROLE_HUMAN
    return Principal(
        role=role,
        actor_type="user",
        actor_id=user.id,
        user_id=user.id,
        user_kind="human",
        username=user.username,
        client_host=client_host,
    )


async def load_user_by_token(session: AsyncSession, raw_token: str):
    """按访问码哈希反查用户。O(1)，唯一索引。"""
    from .tenant import User, hash_token

    if not raw_token:
        return None
    digest = hash_token(raw_token)
    return (
        await session.execute(select(User).where(User.token_hash == digest))
    ).scalars().first()


async def resolve(
    *,
    authorization: str | None,
    client_host: str | None,
    session: AsyncSession,
    settings,
) -> Principal:
    """解析请求身份。无法判定时抛 AuthError（调用方转 401）。"""
    token = _extract_bearer(authorization)
    host = client_host or ""

    if token:
        user = await load_user_by_token(session, token)
        if user is None:
            # 不区分"码不存在"与"码已重置"，避免被用来探测
            raise AuthError("访问码无效，请重新输入或用管理员重置")
        if user.disabled:
            raise AuthError("该账号已停用，请联系管理员", status=403)
        return _principal_of(user, host)

    # ---- 无 token：只放行回环地址（本地开发 / 单元测试 / 运维自检）----
    if host not in LOCAL_HOSTS:
        raise AuthError("缺少 Authorization: Bearer <访问码>")

    allow_local = getattr(settings, "allow_local_owner", True)
    if not allow_local:
        raise AuthError("本机免登录已关闭，请使用访问码")

    return Principal(
        role=ROLE_LOCAL,
        actor_type="user",
        actor_id="local",
        user_id=LOCAL_OWNER_ID,
        user_kind="human",
        username="local",
        client_host=host,
    )


def check_tool(principal: Principal, tool: str) -> None:
    """角色级工具白名单（第二道闸）。"""
    if principal.role != ROLE_AGENT:
        return
    for prefix in AGENT_FORBIDDEN_PREFIXES:
        if tool.startswith(prefix):
            raise AuthError(f"agent 角色禁止调用 {prefix}* 工具", status=403)


def check_ops(principal: Principal) -> None:
    """运维类工具仅管理员可用。"""
    if principal.role in (ROLE_ADMIN, ROLE_LOCAL):
        return
    raise AuthError("仅管理员可执行该操作", status=403)
