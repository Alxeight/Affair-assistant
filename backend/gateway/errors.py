"""工具内的可预期异常。

约定：handler 抛 ToolException 表示"业务上不能做"，网关会把它翻译成
对应的错误码并照常写审计；抛其他异常一律视为 INTERNAL_ERROR。
"""

from __future__ import annotations

from .schemas import ErrorCode


class ToolException(Exception):
    code: str = ErrorCode.INTERNAL_ERROR

    def __init__(self, message: str, *, fields: list[str] | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.fields = fields
        if code:
            self.code = code


class PermissionDenied(ToolException):
    code = ErrorCode.PERMISSION_DENIED


class NotFound(ToolException):
    """目标不存在（REST 层映射 404）。别用 INTERNAL_ERROR 兜——那会被当成服务故障。"""

    code = ErrorCode.NOT_FOUND


class ValidationFailed(ToolException):
    code = ErrorCode.VALIDATION_FAILED


class Conflict(ToolException):
    code = ErrorCode.CONFLICT
