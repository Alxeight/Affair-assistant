"""meeting REST API 测试：rooms CRUD / SSE 发言流 / AI 配置读写（管理台）。"""

from __future__ import annotations

import json

import httpx
import pytest

from tests.conftest import invoke, ok, user


def _sse_events(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        ev, data = "", {}
        for line in block.splitlines():
            if line.startswith("event: "):
                ev = line[7:].strip()
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        if ev:
            out.append((ev, data))
    return out


async def test_rooms_http_crud(client: httpx.AsyncClient) -> None:
    resp = await client.post("/api/v1/meeting/rooms", json={"title": "HTTP 建室"})
    assert resp.status_code == 201
    room_id = resp.json()["room"]["id"]

    resp = await client.get("/api/v1/meeting/rooms")
    assert resp.json()["total"] >= 1
    assert any(r["id"] == room_id for r in resp.json()["items"])

    resp = await client.patch(
        f"/api/v1/meeting/rooms/{room_id}", json={"mode": "round_robin", "round_limit": 2}
    )
    assert resp.json()["room"]["mode"] == "round_robin"

    resp = await client.get(f"/api/v1/meeting/rooms/{room_id}")
    assert resp.json()["room"]["current_round"] == 0
    assert len(resp.json()["room"]["participants"]) == 6      # host + 五卡

    resp = await client.delete(f"/api/v1/meeting/rooms/{room_id}")
    assert resp.json()["ok"] is True


async def test_send_sse_stream(client: httpx.AsyncClient) -> None:
    # 经 HTTP 工具端点创建事务（与前端同路径），并绑定到会议室
    resp = await client.post("/api/v1/tools/invoke", json={
        "tool": "affair.create",
        "params": {"title": "SSE 验证事务", "level": "A", "category": "工作"},
        "actor": {"type": "user", "id": "api-test"},
    })
    assert resp.json()["ok"], resp.text
    affair_id = resp.json()["data"]["id"]
    resp = await client.post(
        "/api/v1/meeting/rooms",
        json={"title": "SSE 室", "bind_affair_ids": [affair_id]},
    )
    room_id = resp.json()["room"]["id"]

    resp = await client.post(
        f"/api/v1/meeting/rooms/{room_id}/send",
        json={"content": "这个 SSE 验证事务怎么处理？", "require_suggestion": True},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = _sse_events(resp.text)
    names = [e for e, _ in events]
    assert names[0] == "message"                          # 用户消息回显
    assert "stage" in names                               # AI 思考阶段
    assert "chunk" in names                               # 打字机分块
    assert names[-1] == "done"
    kinds = [d.get("kind") for _, d in events if _ == "message"]
    assert "tool_call" in kinds and "tool_result" in kinds
    assert "suggestion" in kinds                          # 四段式建议
    texts = [d["content"] for _, d in events
             if _ == "message" and d.get("kind") == "text" and d.get("sender_role") != "host"]
    assert any("SSE 验证事务" in t for t in texts)       # 引用真实标题


async def test_ai_config_powerless_then_save(
    client: httpx.AsyncClient, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import meeting.router as router_mod

    env_file = tmp_path / ".env"
    env_file.write_text("AI_BASE_URL=\nAI_API_KEY=\n", encoding="utf-8")
    monkeypatch.setattr(router_mod, "BASE_DIR", tmp_path)

    # 未配置 → 没电状态
    resp = await client.get("/api/v1/ai/config")
    body = resp.json()
    assert body["cloud_state"] in ("no_endpoint", "no_key")
    assert body["powerless_message"].startswith("智能体没电了")

    # 管理台保存 → 状态就绪（KEY 不回显明文）
    resp = await client.put("/api/v1/ai/config", json={
        "ai_base_url": "https://api.example.com/v1",
        "ai_api_key": "sk-test-not-real-key-123",
        "ai_model_name": "test-model",
        "apply_to_personas": True,
    })
    body = resp.json()
    assert body["cloud_state"] == "ready"
    assert body["personas_switched"] == 5                 # 五卡切云端
    assert "AI_API_KEY=sk-test-not-real-key-123" in env_file.read_text(encoding="utf-8")

    resp = await client.get("/api/v1/ai/config")
    body = resp.json()
    assert body["cloud_state"] == "ready"
    assert body["has_key"] is True
    assert "sk-test" not in body["key_masked"] or body["key_masked"].startswith("sk-***")

    # 切回本地模拟
    resp = await client.put("/api/v1/ai/config", json={"apply_to_personas": True})
    body = resp.json()
    assert body["cloud_state"] == "ready"                 # KEY 仍在（空值不覆盖）


async def test_usage_endpoint(client: httpx.AsyncClient) -> None:
    resp = await client.post("/api/v1/meeting/rooms", json={"title": "用量室"})
    room_id = resp.json()["room"]["id"]
    await client.post(
        f"/api/v1/meeting/rooms/{room_id}/send", json={"content": "怎么看？"}
    )
    resp = await client.get("/api/v1/meeting/usage")
    body = resp.json()
    assert body["ok"] is True
    assert body["calls"] >= 1 and body["tokens"] > 0
