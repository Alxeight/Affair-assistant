"""租户归属统一定义（v1.0）。

为什么单独一个文件：
    `core/tenant.py` 要引 cryptography（加解密用户密钥），而模型层不该被这个
    依赖牵连。这里只放一个 mixin，保持 ORM 层零第三方依赖。

约定：
    - `owner_id` 存在 = 该行属于某个用户；空串 = 迁移遗留的无主数据
    - 所有查询必须经 BaseRepository 注入 owner 条件，禁止在业务代码里手写
      `where(owner_id=...)` —— 漏一处就是串号，交给基类才不会漏
"""

from __future__ import annotations

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

OWNER_LEN = 26


class OwnedMixin:
    """业务实体必须继承，表示"这行数据属于谁"。"""

    owner_id: Mapped[str] = mapped_column(
        String(OWNER_LEN), nullable=False, default="", index=True
    )
