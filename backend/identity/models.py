"""身份层模型出口。

真正的映射定义在 core/tenant.py（与加密、口令工具放在一起，避免循环导入）。
这里只做转发，让 `from identity.models import User` 这种写法成立。
"""

from core.tenant import InviteCode, User

__all__ = ["User", "InviteCode"]
