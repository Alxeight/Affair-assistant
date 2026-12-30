"""统一信封模型（FR-CORE-04）。

所有调用，无论走 REST、MCP 还是内部直接调用，返回体结构完全一致：
{ ok, data, error{code,message,fields}, request_id, trace_id, meta }
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

ActorType = Literal["user", "ai", "system"]


class ErrorCode:
    OK = "ok"
    NOT_FOUND = "NOT_FOUND"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    CONFLICT = "CONFLICT"


class Actor(BaseModel):
    type: ActorType = "user"
    id: str = "user"


class InvokeRequest(BaseModel):
    tool: str = Field(min_length=1, max_length=64, description="工具名，如 demo.create")
    params: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = Field(default=None, max_length=40, description="幂等键；不传则自动生成")
    actor: Actor | None = Field(default=None, description="M0 调试用；M2 起由鉴权中间件注入")
    trace_id: str | None = Field(default=None, max_length=40)


class ToolError(BaseModel):
    code: str
    message: str
    fields: list[str] | None = None


class Meta(BaseModel):
    elapsed_ms: int = 0
    idempotent_hit: bool = False
    warnings: list[str] = Field(default_factory=list)
    affected: int = 0


class Envelope(BaseModel):
    ok: bool
    data: Any = None
    error: ToolError | None = None
    request_id: str
    trace_id: str
    meta: Meta = Field(default_factory=Meta)

    @classmethod
    def success(cls, data: Any, *, request_id: str, trace_id: str, **meta: Any) -> "Envelope":
        return cls(ok=True, data=data, request_id=request_id, trace_id=trace_id, meta=Meta(**meta))

    @classmethod
    def failure(
        cls,
        code: str,
        message: str,
        *,
        request_id: str,
        trace_id: str,
        fields: list[str] | None = None,
        **meta: Any,
    ) -> "Envelope":
        return cls(
            ok=False,
            error=ToolError(code=code, message=message, fields=fields),
            request_id=request_id,
            trace_id=trace_id,
            meta=Meta(**meta),
        )


class ToolManifestItem(BaseModel):
    name: str
    summary: str
    write: bool
    allowed_actors: list[str]
    params_schema: dict[str, Any]
    # M3 补丁：business / debug。默认 business，保证老客户端不因新字段缺省而报错。
    category: str = "business"
