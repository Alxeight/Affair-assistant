"""JSON-RPC 2.0 与 MCP 协议常量（FR-IF-01）。

M2 不引官方 `mcp` SDK，自实现三个方法所需的协议子集：
- 传输：stdio 逐行 JSON（MCP 规定一行一条消息，不打包）
- 方法：`initialize` / `notifications/initialized` / `ping` / `tools/list` / `tools/call`
- 错误：JSON-RPC 标准错误码 + 业务错误走 `tools/call` 的 `isError` 结果（不是协议错误）

设计边界：**本模块只做协议格式，不含任何业务语义**。业务全部经 ToolGateway。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

# ---- MCP 协议版本 -------------------------------------------------------
# 服务端同时兼容以下版本；客户端请求哪个就回哪个，不认识则回落 LATEST。
LATEST_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)

SERVER_NAME = "affairs-butler-mcp"
SERVER_TITLE = "事务管家 · AI 接口"

# ---- JSON-RPC 2.0 标准错误码 -------------------------------------------
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


@dataclass
class JsonRpcError(Exception):
    """协议层错误：直接作为 JSON-RPC error 返回，不进入工具网关。"""

    code: int
    message: str
    data: dict[str, Any] | None = None

    def __str__(self) -> str:  # pragma: no cover - 仅日志用
        return f"[{self.code}] {self.message}"

    def to_response(self, request_id: Any) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}


@dataclass
class Request:
    """解析后的一条 JSON-RPC 请求。notification=True 时不回包。"""

    id: Any
    method: str
    params: dict[str, Any] = field(default_factory=dict)
    notification: bool = False


def parse_message(raw: str | bytes | dict[str, Any]) -> Request:
    """把一行输入解析成 Request；格式不合法一律抛 JsonRpcError。

    id 允许 string / number / null（null 在 JSON-RPC 里等同一个合法 id，
    但 MCP 客户端不会用，这里按普通 id 处理并原样回传）。
    """
    if isinstance(raw, (str, bytes)):
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise JsonRpcError(PARSE_ERROR, f"JSON 解析失败：{exc}") from exc
    else:
        payload = raw

    if not isinstance(payload, dict):
        raise JsonRpcError(INVALID_REQUEST, "请求必须是 JSON 对象")
    if payload.get("jsonrpc") != "2.0":
        raise JsonRpcError(INVALID_REQUEST, "缺少或错误的 jsonrpc 版本，应为 \"2.0\"")

    method = payload.get("method")
    if not isinstance(method, str) or not method:
        raise JsonRpcError(INVALID_REQUEST, "缺少 method 字段")

    params = payload.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_PARAMS, "params 必须是对象")

    return Request(
        id=payload.get("id"),
        method=method,
        params=params,
        notification="id" not in payload,
    )


def make_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def negotiate_version(requested: Any) -> str:
    """版本协商：认识就回原版，不认识就回服务端最新版（协议允许的降级方式）。"""
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return LATEST_PROTOCOL_VERSION


def dumps(payload: dict[str, Any]) -> str:
    """紧凑序列化：省带宽，且保证一行（stdio 传输的分帧要求）。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


__all__ = [
    "LATEST_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "SERVER_NAME",
    "SERVER_TITLE",
    "PARSE_ERROR",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "INVALID_PARAMS",
    "INTERNAL_ERROR",
    "JsonRpcError",
    "Request",
    "parse_message",
    "make_result",
    "negotiate_version",
    "dumps",
]
