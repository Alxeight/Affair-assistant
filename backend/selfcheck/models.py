"""M0 自检实体。

不是业务表：只用于让内核层的软删除、仓储过滤、时间规范、事件投递、审计
在真实数据库上有可验证的落点。M1 起由 affairs 取代，本表可随迁移下线。
"""

from __future__ import annotations

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from core.repository import BaseRepository
from core.softdelete import SoftDeleteMixin


class DemoRecord(SoftDeleteMixin, Base):
    __tablename__ = "demo_records"

    id: Mapped[str] = mapped_column(String(26), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    remark: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    start_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)


class DemoRepository(BaseRepository[DemoRecord]):
    """演示业务模块如何复用内核仓储基类：只声明模型，查询隔离自动继承。"""

    model = DemoRecord
