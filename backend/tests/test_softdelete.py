"""软删除与查询隔离（FR-CORE-05）。

验收口径：事务软删除后，常规查询（列表/计数）必须查不到；
回收站可见；恢复后回到 archived 而不是 active。
"""

from __future__ import annotations

from app import Container
from gateway.schemas import Actor


def user(actor_id: str = "user") -> Actor:
    return Actor(type="user", id=actor_id)


async def test_soft_delete_hides_from_default_query(container: Container) -> None:
    created = await container.gateway.invoke("demo.create", {"title": "待删除"}, user())
    record_id = created.data["id"]

    visible = await container.gateway.invoke("demo.query", {}, user())
    assert visible.data["total"] == 1

    deleted = await container.gateway.invoke(
        "demo.delete", {"id": record_id, "reason": "不再需要"}, user()
    )
    assert deleted.ok is True
    assert deleted.data["status"] == "deleted"
    assert deleted.data["deleted_by"] == "user"

    hidden = await container.gateway.invoke("demo.query", {}, user())
    assert hidden.data["total"] == 0
    assert hidden.data["items"] == []


async def test_recycle_bin_visible_with_include_deleted(container: Container) -> None:
    created = await container.gateway.invoke("demo.create", {"title": "回收站样本"}, user())
    record_id = created.data["id"]
    await container.gateway.invoke("demo.delete", {"id": record_id}, user())

    trash = await container.gateway.invoke("demo.query", {"include_deleted": True}, user())
    assert trash.data["total"] == 1
    assert trash.data["items"][0]["status"] == "deleted"

    # 显式按状态过滤也可以
    only_deleted = await container.gateway.invoke(
        "demo.query", {"include_deleted": True, "status": ["deleted"]}, user()
    )
    assert only_deleted.data["total"] == 1


async def test_restore_returns_to_archived(container: Container) -> None:
    created = await container.gateway.invoke("demo.create", {"title": "恢复样本"}, user())
    record_id = created.data["id"]
    await container.gateway.invoke("demo.delete", {"id": record_id}, user())

    restored = await container.gateway.invoke("demo.restore", {"id": record_id}, user())
    assert restored.ok is True
    assert restored.data["status"] == "archived"
    assert restored.data["deleted_at"] is None
    assert restored.data["deleted_by"] is None

    visible = await container.gateway.invoke("demo.query", {}, user())
    assert visible.data["total"] == 1


async def test_restore_twice_conflicts(container: Container) -> None:
    created = await container.gateway.invoke("demo.create", {"title": "重复恢复"}, user())
    record_id = created.data["id"]
    await container.gateway.invoke("demo.delete", {"id": record_id}, user())
    await container.gateway.invoke("demo.restore", {"id": record_id}, user())

    again = await container.gateway.invoke("demo.restore", {"id": record_id}, user())
    assert again.ok is False
    assert again.error is not None and again.error.code == "CONFLICT"


async def test_user_hard_delete_removes_row(container: Container) -> None:
    created = await container.gateway.invoke("demo.create", {"title": "物理删除"}, user())
    record_id = created.data["id"]

    result = await container.gateway.invoke(
        "demo.delete", {"id": record_id, "hard": True, "reason": "清理演示数据"}, user()
    )
    assert result.ok is True
    assert result.data["hard_deleted"] is True

    trash = await container.gateway.invoke("demo.query", {"include_deleted": True}, user())
    assert trash.data["total"] == 0
