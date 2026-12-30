"""MCP 桥到后端的两种适配器（FR-IF-01）。

MCP 桥**不持有数据库、不持有 Session、不调 Service**——它必须回打 ToolGateway。
这不是洁癖：限流计数与幂等记录都在后端进程内，桥自己直连 DB 会立刻分裂成两套状态。

两种实现，同一个 `ToolBackend` 契约：
- `HttpBackendClient`：stdio 模式用。MCP 是独立子进程，只能走 HTTP 回打 127.0.0.1:8000。
- `GatewayBackendClient`：进程内调试通道（POST /api/v1/mcp/rpc）用，省一次 HTTP 自环。

两者都返回**与 REST 完全相同的信封 dict**——这是契约测试能对拍的前提。
"""

from __future__ import annotations

import os
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


class BackendUnavailable(RuntimeError):
    """后端进程没起、端口不通、超时——属于环境问题，不是业务错误。"""


class BackendProtocolError(RuntimeError):
    """后端返回了非信封结构（版本不匹配或中间层改写）。"""


@runtime_checkable
class ToolBackend(Protocol):
    async def invoke(
        self,
        tool: str,
        params: dict[str, Any],
        *,
        actor_type: str,
        actor_id: str,
        request_id: str | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]: ...

    async def healthz(self) -> dict[str, Any]: ...


class HttpBackendClient:
    """回打 REST 网关。MCP 的 stdio 子进程用它。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        *,
        token: str | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        trust_env: bool | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout
        # M5 双 token：stdio 桥是 AI 身份，默认读 AGENT_TOKEN。
        # 未配置时留空 → 后端处于「仅本机」模式，回环访问照常可用。
        self._token = (token if token is not None else os.environ.get("AGENT_TOKEN", "")).strip()
        self._transport = transport
        self._client = client
        self._owned = client is None
        # 回环地址一律不吃 HTTP_PROXY：机器上开着 Clash/VPN 时，
        # 环境代理会把 127.0.0.1 也劫走，表现为「curl 通、Python 不通」。
        if trust_env is None:
            host = (urlsplit(self.base_url).hostname or "").lower()
            trust_env = host not in _LOOPBACK_HOSTS
        self._trust_env = trust_env

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self._timeout,
                transport=self._transport,
                trust_env=self._trust_env,
            )
        return self._client

    async def aclose(self) -> None:
        if self._owned and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    async def invoke(
        self,
        tool: str,
        params: dict[str, Any],
        *,
        actor_type: str,
        actor_id: str,
        request_id: str | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        client = await self._get_client()
        body: dict[str, Any] = {
            "tool": tool,
            "params": params,
            "actor": {"type": actor_type, "id": actor_id},
        }
        if request_id:
            body["request_id"] = request_id
        if trace_id:
            body["trace_id"] = trace_id
        try:
            resp = await client.post(
                "/api/v1/tools/invoke", json=body, headers=self._auth_headers()
            )
        except httpx.HTTPError as exc:
            raise BackendUnavailable(
                f"无法连接事务管家后端 {self.base_url}：{exc}。"
                "请先启动 backend/run.bat，并确认 GET /healthz 返回 ok=true"
            ) from exc

        if resp.status_code >= 500:
            raise BackendProtocolError(f"后端返回 HTTP {resp.status_code}：{resp.text[:200]}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise BackendProtocolError(f"后端返回非 JSON：{resp.text[:200]}") from exc
        if not isinstance(payload, dict) or "ok" not in payload:
            raise BackendProtocolError(f"后端返回非信封结构：{str(payload)[:200]}")
        return payload

    async def healthz(self) -> dict[str, Any]:
        client = await self._get_client()
        try:
            resp = await client.get("/healthz")
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BackendUnavailable(f"健康检查失败：{exc}") from exc


class GatewayBackendClient:
    """进程内直连 ToolGateway。供 /api/v1/mcp/rpc 调试通道使用。

    传的是同一个 `gateway.invoke()`——和 REST 路由调用的是同一个方法、同一个
    限流桶、同一张幂等表，因此不存在「MCP 通道限额翻倍」的问题。
    """

    def __init__(self, gateway: Any, healthz: Any = None) -> None:
        self._gateway = gateway
        self._healthz = healthz

    async def invoke(
        self,
        tool: str,
        params: dict[str, Any],
        *,
        actor_type: str,
        actor_id: str,
        request_id: str | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        from gateway.schemas import Actor

        envelope = await self._gateway.invoke(
            tool,
            params,
            Actor(type=actor_type, id=actor_id),
            request_id=request_id,
            trace_id=trace_id,
        )
        return envelope.model_dump()

    async def healthz(self) -> dict[str, Any]:
        if self._healthz is None:
            return {"ok": True}
        result = self._healthz()
        if hasattr(result, "__await__"):
            result = await result
        return result


__all__ = [
    "BackendUnavailable",
    "BackendProtocolError",
    "ToolBackend",
    "HttpBackendClient",
    "GatewayBackendClient",
]
