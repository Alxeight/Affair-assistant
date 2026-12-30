"""ToolGateway 五段流水线（FR-CORE-04）。

覆盖规格要求的全部异常路径：未注册 / 鉴权拒绝 / 校验失败 / 幂等命中 / 限流 / 内部错误，
并验证"失败也写审计"与"AI 硬删在鉴权段被拦"。
"""

from __future__ import annotations

from app import Container
from gateway.schemas import Actor, ErrorCode


def user(actor_id: str = "user") -> Actor:
    return Actor(type="user", id=actor_id)


def ai(model_id: str = "model_planner") -> Actor:
    return Actor(type="ai", id=model_id)


async def test_unregistered_tool(container: Container) -> None:
    env = await container.gateway.invoke("nope.tool", {}, user())
    assert env.ok is False
    assert env.error is not None and env.error.code == ErrorCode.NOT_FOUND
    assert env.request_id and env.trace_id


async def test_validation_failed_returns_fields(container: Container) -> None:
    env = await container.gateway.invoke("demo.create", {"title": ""}, user())
    assert env.ok is False
    assert env.error is not None
    assert env.error.code == ErrorCode.VALIDATION_FAILED
    assert env.error.fields == ["title"]


async def test_ai_cannot_restore(container: Container) -> None:
    created = await container.gateway.invoke("demo.create", {"title": "甲"}, user())
    record_id = created.data["id"]
    await container.gateway.invoke("demo.delete", {"id": record_id, "reason": "测试"}, user())

    env = await container.gateway.invoke("demo.restore", {"id": record_id}, ai())
    assert env.error is not None and env.error.code == ErrorCode.PERMISSION_DENIED


async def test_ai_hard_delete_blocked_at_auth_stage(container: Container) -> None:
    created = await container.gateway.invoke("demo.create", {"title": "乙"}, user())
    record_id = created.data["id"]

    env = await container.gateway.invoke("demo.delete", {"id": record_id, "hard": True}, ai())
    assert env.ok is False
    assert env.error is not None and env.error.code == ErrorCode.PERMISSION_DENIED

    # 数据仍在（不是拦在 handler 里）
    still = await container.gateway.invoke("demo.query", {"include_deleted": True}, user())
    assert any(item["id"] == record_id for item in still.data["items"])

    # 审计必须留痕，且参数只存 hash
    rows = await container.gateway.audit.recent(50, tool="demo.delete")
    denied = [r for r in rows if r["result_code"] == ErrorCode.PERMISSION_DENIED]
    assert denied, "鉴权拒绝必须写审计"
    assert all(len(r["params_hash"]) == 16 for r in rows)


async def test_ai_soft_delete_requires_reason(container: Container) -> None:
    """M3 补丁（B2）：demo.delete 已收为 user-only，AI 的「理由必填」改用业务工具验证。

    规则本身没变（AI 软删必须填 reason），只是校验它的载体从自检工具换成了
    affair.delete —— 证明的是真实业务工具上的边界，比拿 demo 表验证更有意义。
    """
    env = await container.gateway.invoke(
        "affair.delete", {"ids": ["01JABCDEFGHJKMNPQRSTVWXYZ0"]}, ai()
    )
    assert env.error is not None
    assert env.error.code == ErrorCode.VALIDATION_FAILED
    assert env.error.fields == ["reason"]


async def test_ai_cannot_call_debug_tools(container: Container) -> None:
    """调试工具能写数据（demo.create / system.echo_write），不能留在 AI 手里。"""
    record = (await container.gateway.invoke("demo.create", {"title": "调试样本"}, user())).data
    cases = [
        ("demo.create", {"title": "AI 不该建得出来"}),
        ("demo.query", {}),
        ("demo.delete", {"id": record["id"], "reason": "AI 尝试"}),
        ("system.echo", {"message": "hi"}),
        ("system.ids.sample", {}),
    ]
    for tool, params in cases:
        env = await container.gateway.invoke(tool, params, ai())
        assert env.ok is False, f"{tool} 不该对 AI 开放"
        assert env.error is not None and env.error.code == ErrorCode.PERMISSION_DENIED

    # 同一个工具对 user 仍然可用（拒绝是身份问题，不是工具坏了）
    assert (await container.gateway.invoke("demo.query", {}, user())).ok is True


async def test_idempotency_single_side_effect(container: Container) -> None:
    request_id = "req_fixed_idem_001"
    first = await container.gateway.invoke(
        "demo.create", {"title": "幂等样本"}, user(), request_id=request_id
    )
    second = await container.gateway.invoke(
        "demo.create", {"title": "幂等样本"}, user(), request_id=request_id
    )

    assert first.ok and second.ok
    assert second.meta.idempotent_hit is True
    assert first.meta.idempotent_hit is False
    assert second.data["id"] == first.data["id"]

    listing = await container.gateway.invoke("demo.query", {"limit": 100}, user())
    assert listing.data["total"] == 1

    audit_rows = await container.gateway.audit.recent(20, tool="demo.create")
    assert len(audit_rows) == 2            # 两次调用都留痕
    assert await container.gateway.idempotency.count() == 1


async def test_rate_limit(container: Container) -> None:
    limit = container.settings.tool_write_rate_limit
    codes = []
    for _ in range(limit + 1):
        env = await container.gateway.invoke("system.echo_write", {"tag": "rl"}, user())
        codes.append(env.error.code if env.error else ErrorCode.OK)

    assert codes[:limit] == [ErrorCode.OK] * limit
    assert codes[-1] == ErrorCode.RATE_LIMITED


async def test_read_and_write_limits_are_separate(container: Container) -> None:
    for _ in range(container.settings.tool_write_rate_limit + 1):
        await container.gateway.invoke("system.echo_write", {}, user())
    # 写被限流后，读仍需可用
    env = await container.gateway.invoke("system.echo", {"message": "still alive"}, user())
    assert env.ok is True


async def test_internal_error_is_structured_and_audited(container: Container) -> None:
    env = await container.gateway.invoke("system.fail", {"message": "boom"}, user())
    assert env.ok is False
    assert env.error is not None and env.error.code == ErrorCode.INTERNAL_ERROR

    rows = await container.gateway.audit.recent(20, tool="system.fail")
    assert any(r["result_code"] == ErrorCode.INTERNAL_ERROR for r in rows)


async def test_ai_call_emits_event(container: Container) -> None:
    from core import event_names

    await container.gateway.invoke("system.echo", {"message": "hi"}, ai())
    await container.bus.drain()
    await container.bus.flush_pending()
    rows = await container.bus.recent(20, event=event_names.AI_TOOL_CALLED)
    assert rows and rows[0]["payload"]["tool"] == "system.echo"
