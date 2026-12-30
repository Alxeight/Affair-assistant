"""LLM Provider 层（FR-AI-01）：统一协议 + 三类内置实现。

- MockProvider       v1.0 主力：零成本离线，规则引擎读真实事务上下文
- EchoProvider       调试：原样回显，验证链路连通
- OpenAICompatible   云端直连：OpenAI Chat Completions 协议 + 函数调用

「智能体没电了」统一检测（用户需求 #3）：
无可用 API-KEY / 鉴权失败 / 余额不足 → 抛 PowerlessError，
orchestrator 统一翻译成"智能体没电了"消息并降级 Mock 继续讨论。
密钥纪律：只从 settings（.env）读取，绝不落库、绝不入日志（core.logging 值级脱敏兜底）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from core.config import Settings

from .mock_brain import AffairBrief, mock_reply
from .models import AiModel

# ---------------------------------------------------------------- 数据契约
POWERLESS_MESSAGES: dict[str, str] = {
    "no_key": "智能体没电了：未配置可用的 API-KEY。请打开管理台填写后重试。",
    "auth_failed": "智能体没电了：API-KEY 无效或已过期，请到管理台更新。",
    "no_balance": "智能体没电了：该 API 账户余额不足或已欠费，请充值后再试。",
    "no_endpoint": "智能体没电了：未配置云端端点（AI_BASE_URL），请到管理台填写。",
}


class PowerlessError(Exception):
    """智能体没电了（无 KEY / 鉴权失败 / 余额不足）。不可重试，直接降级。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(POWERLESS_MESSAGES.get(reason, f"智能体没电了：{reason}"))


class ProviderError(Exception):
    """可重试的云端故障（网络/超时/5xx）。重试耗尽后降级 Mock。"""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        self.status = status
        super().__init__(message)


@dataclass
class ChatMessage:
    role: str                       # system | user | assistant | tool
    content: str
    tool_call_id: str | None = None
    name: str | None = None


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class Completion:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    finish_reason: str = "stop"
    model_id: str = ""
    elapsed_ms: int = 0


class LLMProvider(Protocol):
    async def completion(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        **ctx: Any,
    ) -> Completion: ...

    async def health_check(self) -> tuple[bool, str]:
        """(ok, detail)。detail 为空串表示健康。"""


def _est_tokens(text: str) -> int:
    """无 tokenizer 依赖的粗估（中文约 1 字 ≈ 0.7 token，英文约 4 字符 ≈ 1 token）。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    rest = len(text) - cjk
    return max(1, int(cjk * 0.7 + rest / 4))


# ================================================================ Mock
class MockProvider:
    """规则引擎（mock_brain）。认知只来自 ctx 注入的真实事务（经 ToolGateway 取得）。"""

    def __init__(self, model: AiModel) -> None:
        self.model = model

    async def completion(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        **ctx: Any,
    ) -> Completion:
        start = time.monotonic()
        affairs = [a for a in ctx.get("affairs", []) if isinstance(a, AffairBrief)]
        history = list(ctx.get("history", []))
        topic = ctx.get("topic") or _first_user_text(messages) or "当前议题"
        content = mock_reply(
            self.model.role, affairs=affairs, history=history, topic=topic
        )
        text_all = "".join(m.content for m in messages)
        return Completion(
            content=content,
            tokens_in=_est_tokens(text_all),
            tokens_out=_est_tokens(content),
            finish_reason="stop",
            model_id=self.model.id,
            elapsed_ms=int((time.monotonic() - start) * 1000) + 5,
        )

    async def health_check(self) -> tuple[bool, str]:
        return True, ""


def _first_user_text(messages: list[ChatMessage]) -> str | None:
    for m in messages:
        if m.role == "user" and m.content:
            return m.content[:80]
    return None


# ================================================================ Echo
class EchoProvider:
    """链路自检：回显最后一条输入，附固定 token 计数。"""

    def __init__(self, model: AiModel) -> None:
        self.model = model

    async def completion(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        **ctx: Any,
    ) -> Completion:
        start = time.monotonic()
        last = messages[-1].content if messages else ""
        content = f"[echo:{self.model.role}] {last}"
        return Completion(
            content=content,
            tokens_in=_est_tokens("".join(m.content for m in messages)),
            tokens_out=42,
            finish_reason="stop",
            model_id=self.model.id,
            elapsed_ms=int((time.monotonic() - start) * 1000) + 1,
        )

    async def health_check(self) -> tuple[bool, str]:
        return True, ""


# ================================================================ OpenAI 兼容
class OpenAICompatibleProvider:
    """云端直连。密钥从 settings（.env）读取；api_key_ref 只存变量名。

    DeepSeek 兼容注意（开工前核实）：人格卡讨论不开 thinking 模式，
    避免 reasoning_content 回传问题；tool_choice 用 auto 不用 required。
    """

    def __init__(self, model: AiModel, settings: Settings) -> None:
        self.model = model
        self.settings = settings

    def _endpoint(self) -> str:
        base = (self.model.endpoint or self.settings.ai_base_url or "").rstrip("/")
        if not base:
            raise PowerlessError("no_endpoint")
        return f"{base}/chat/completions"

    def _headers(self) -> dict[str, str]:
        key = self.settings.ai_api_key.strip()
        if not key:
            raise PowerlessError("no_key")
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _model_name(self) -> str:
        return self.model.model_name or self.settings.ai_model_name

    async def completion(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        **ctx: Any,
    ) -> Completion:
        start = time.monotonic()
        payload: dict[str, Any] = {
            "model": self._model_name(),
            "messages": [
                {"role": m.role, "content": m.content}
                for m in messages
                if m.role in ("system", "user", "assistant")
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        async with httpx.AsyncClient(timeout=self.model.timeout_ms / 1000) as client:
            resp = await client.post(
                self._endpoint(), json=payload, headers=self._headers()
            )
        self._classify_error(resp)
        data = resp.json()

        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls = [
            ToolCall(
                id=tc.get("id", ""),
                name=(tc.get("function") or {}).get("name", ""),
                arguments=_parse_json_args((tc.get("function") or {}).get("arguments")),
            )
            for tc in msg.get("tool_calls") or []
        ]
        usage = data.get("usage") or {}
        return Completion(
            content=msg.get("content") or "",
            tool_calls=tool_calls,
            tokens_in=int(usage.get("prompt_tokens") or 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
            finish_reason=choice.get("finish_reason") or "stop",
            model_id=self.model.id,
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )

    def _classify_error(self, resp: httpx.Response) -> None:
        """把云端错误分拣为：没电（不可重试）/ 故障（可重试）。

        报错必须带上云端返回的原始错误详情（如 Model Not Exist），
        只报「云端返回 400」用户无法定位是端点、模型名还是参数问题。
        """
        detail, body_lower = _error_detail(resp)
        if resp.status_code in (401, 403):
            raise PowerlessError("auth_failed")
        if resp.status_code == 402 or (
            "insufficient" in body_lower or "balance" in body_lower or "arrear" in body_lower
            or ("quota" in body_lower and "exceeded" in body_lower)
        ):
            raise PowerlessError("no_balance")
        if resp.status_code >= 400:
            msg = f"云端返回 {resp.status_code}"
            if detail:
                msg += f"：{detail}"
            raise ProviderError(
                msg, status=resp.status_code
            )

    async def health_check(self) -> tuple[bool, str]:
        """轻量探测：调 1 token 补全。没电类错误直接上报，其余视为暂时故障。"""
        try:
            completion = await self.completion(
                [ChatMessage(role="user", content="ping")], max_tokens=1
            )
            return True, ""
        except PowerlessError as exc:
            return False, str(exc)
        except (ProviderError, httpx.HTTPError) as exc:
            return False, f"云端连接异常：{exc}"


def _error_detail(resp: httpx.Response) -> tuple[str, str]:
    """提取云端错误体的可读详情。

    返回 (detail, body_lower)：detail 是 OpenAI 兼容格式 error.message（截 200 字），
    body_lower 是整段小写文本（供余额类关键词匹配，非 JSON 体也能命中）。
    """
    raw = resp.text[:2000]
    detail = ""
    try:
        data = resp.json()
    except Exception:
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            detail = str(err["message"])[:200]
        elif isinstance(data.get("message"), str):
            detail = data["message"][:200]
    return detail, raw.lower()


def _parse_json_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    import json

    try:
        return json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}


# ================================================================ 工厂
def build_provider(model: AiModel, settings: Settings) -> LLMProvider:
    if model.provider_type == "echo":
        return EchoProvider(model)
    if model.provider_type == "openai_compatible":
        return OpenAICompatibleProvider(model, settings)
    return MockProvider(model)


def cloud_powerless_reason(settings: Settings) -> str | None:
    """管理台/健康接口用：当前云端配置是否处于「没电」状态。"""
    if not (settings.ai_base_url or "").strip():
        return "no_endpoint"
    if not (settings.ai_api_key or "").strip():
        return "no_key"
    return None
