"""Provider 层测试：Mock 规则引擎铁律 / 没电分类 / Echo / 工厂（FR-AI-01）。"""

from __future__ import annotations

import httpx
import pytest

from core.config import Settings
from meeting.mock_brain import EMPTY_REPLY, AffairBrief, mock_reply
from meeting.models import AiModel
from meeting.providers import (
    ChatMessage,
    EchoProvider,
    MockProvider,
    OpenAICompatibleProvider,
    PowerlessError,
    ProviderError,
    build_provider,
    cloud_powerless_reason,
)


def _model(provider_type: str = "mock", role: str = "planner") -> AiModel:
    return AiModel(
        id="01TESTMODEL0000000000000000",
        name="测试",
        role=role,
        provider_type=provider_type,
        persona="p",
        avatar_color="#000000",
        created_at="2026-11-06T00:00:00+00:00",
        updated_at="2026-11-06T00:00:00+00:00",
    )


def _brief(**kw) -> AffairBrief:
    base = dict(
        id="01AFFAIRTEST000000000000000",
        title="修复数据导出接口",
        level="A",
        status="active",
        progress=40,
        hours_left=32.0,
        category="工作",
        subtasks={"total": 4, "done": 1},
    )
    base.update(kw)
    return AffairBrief(**base)


# ---------------------------------------------------------------- Mock 铁律
def test_mock_empty_context_admits_no_data() -> None:
    """铁律：无数据必须承认，不得编造事务标题。"""
    for role in ("planner", "executor", "risk_officer", "skeptic"):
        reply = mock_reply(role, affairs=[], history=[], topic="排期")
        assert reply == EMPTY_REPLY
        assert "未查询到相关事务" in reply


def test_mock_recorder_empty_also_admits() -> None:
    assert mock_reply("recorder", affairs=[], history=[], topic="t") == EMPTY_REPLY


def test_mock_replies_reference_real_titles() -> None:
    affairs = [_brief()]
    for role in ("planner", "executor", "risk_officer"):
        reply = mock_reply(role, affairs=affairs, history=[], topic="排期")
        assert "修复数据导出接口" in reply          # 引用真实标题
        assert "未查询到相关事务" not in reply


def test_mock_risk_officer_targets_A_level() -> None:
    affairs = [
        _brief(title="低优杂事", level="C", hours_left=200),
        _brief(title="A 级临期", level="A", hours_left=10),
    ]
    reply = mock_reply("risk_officer", affairs=affairs, history=[], topic="t")
    assert "A 级临期" in reply


def test_mock_skeptic_challenges_latest_opinion() -> None:
    history = [
        {"kind": "text", "sender_role": "planner", "content": "先修导出接口再谈上线"},
    ]
    reply = mock_reply("skeptic", affairs=[_brief()], history=history, topic="t")
    assert "相反" in reply


# ---------------------------------------------------------------- Provider 协议
async def test_mock_provider_completion_shape() -> None:
    p = MockProvider(_model(role="executor"))
    out = await p.completion(
        [ChatMessage(role="user", content="怎么排期")],
        affairs=[_brief()],
        history=[],
        topic="排期",
    )
    assert out.model_id == "01TESTMODEL0000000000000000"
    assert out.tokens_in > 0 and out.tokens_out > 0
    assert "修复数据导出接口" in out.content


async def test_echo_provider_roundtrip() -> None:
    p = EchoProvider(_model(provider_type="echo"))
    out = await p.completion([ChatMessage(role="user", content="ping-链路")])
    assert "ping-链路" in out.content
    assert out.tokens_out == 42


def test_build_provider_factory() -> None:
    s = Settings(database_url="sqlite+aiosqlite:///:memory:", skip_migration_check=True)
    assert isinstance(build_provider(_model("mock"), s), MockProvider)
    assert isinstance(build_provider(_model("echo"), s), EchoProvider)
    assert isinstance(
        build_provider(_model("openai_compatible"), s), OpenAICompatibleProvider
    )


# ---------------------------------------------------------------- 没电分类
def _cloud(settings_kw: dict | None = None) -> OpenAICompatibleProvider:
    s = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        skip_migration_check=True,
        ai_base_url="https://api.example.com/v1",
        ai_api_key="sk-test-not-real",
        ai_model_name="test-model",
        **(settings_kw or {}),
    )
    return OpenAICompatibleProvider(_model("openai_compatible"), s)


def _bare(**kw) -> Settings:
    """显式清空云端三项：pydantic-settings 会读运行目录的 .env，
    交付包里用户填过 KEY 后，「默认空配置」用例会被污染而失败。"""
    opts: dict = {
        "database_url": "sqlite+aiosqlite:///:memory:",
        "skip_migration_check": True,
        "ai_base_url": "",
        "ai_api_key": "",
        "ai_model_name": "",
    }
    opts.update(kw)
    return Settings(**opts)


def test_powerless_no_key() -> None:
    p = OpenAICompatibleProvider(_model("openai_compatible"), _bare())
    with pytest.raises(PowerlessError) as ei:
        p._headers()
    assert ei.value.reason == "no_key"
    assert "智能体没电了" in str(ei.value)


def test_powerless_no_endpoint() -> None:
    p = OpenAICompatibleProvider(_model("openai_compatible"), _bare())
    with pytest.raises(PowerlessError) as ei:
        p._endpoint()
    assert ei.value.reason == "no_endpoint"


def test_classify_auth_and_balance() -> None:
    p = _cloud()
    with pytest.raises(PowerlessError) as e1:
        p._classify_error(httpx.Response(401, request=httpx.Request("POST", "https://x")))
    assert e1.value.reason == "auth_failed"

    with pytest.raises(PowerlessError) as e2:
        p._classify_error(httpx.Response(402, request=httpx.Request("POST", "https://x")))
    assert e2.value.reason == "no_balance"

    with pytest.raises(PowerlessError) as e3:
        p._classify_error(
            httpx.Response(
                400,
                json={"error": {"message": "Insufficient Balance, please top up"}},
                request=httpx.Request("POST", "https://x"),
            )
        )
    assert e3.value.reason == "no_balance"

    with pytest.raises(ProviderError):
        p._classify_error(httpx.Response(500, request=httpx.Request("POST", "https://x")))


def test_classify_error_carries_cloud_detail() -> None:
    """400 类故障必须带上云端原始错误详情，否则用户无法定位（模型名错误等）。"""
    p = _cloud()
    with pytest.raises(ProviderError) as ei:
        p._classify_error(
            httpx.Response(
                400,
                json={"error": {"message": "Model Not Exist", "code": "invalid_request_error"}},
                request=httpx.Request("POST", "https://x"),
            )
        )
    assert "400" in str(ei.value)
    assert "Model Not Exist" in str(ei.value)

    # 非 JSON 错误体也不能崩，退回纯状态码
    with pytest.raises(ProviderError) as ei2:
        p._classify_error(
            httpx.Response(400, text="<html>Bad Request</html>",
                           request=httpx.Request("POST", "https://x"))
        )
    assert "400" in str(ei2.value)


def test_cloud_powerless_reason_detection() -> None:
    empty = _bare()
    assert cloud_powerless_reason(empty) == "no_endpoint"
    no_key = _bare(ai_base_url="https://api.example.com/v1")
    assert cloud_powerless_reason(no_key) == "no_key"
    ready = _bare(ai_base_url="https://api.example.com/v1", ai_api_key="sk-x")
    assert cloud_powerless_reason(ready) is None
