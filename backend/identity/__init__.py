"""身份模块：注册、登录、邀请码、用户级 AI Key（v1.0）。"""

from .service import IdentityError, IdentityService

__all__ = ["IdentityService", "IdentityError"]
