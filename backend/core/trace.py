"""trace_id 上下文传递（06 文档 §2.2.3）。

HTTP 入口生成 → contextvars → ToolGateway → Service → 日志。
异步任务必须显式传递，线程池会丢上下文。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

from . import ids

_trace_id: ContextVar[Optional[str]] = ContextVar("trace_id", default=None)
_request_id: ContextVar[Optional[str]] = ContextVar("request_id", default=None)


def new_trace_id() -> str:
    return ids.new_id()


def get_trace_id() -> str:
    value = _trace_id.get()
    if value:
        return value
    value = new_trace_id()
    _trace_id.set(value)
    return value


def set_trace_id(value: str) -> None:
    _trace_id.set(value)


def get_request_id() -> Optional[str]:
    return _request_id.get()


def set_request_id(value: Optional[str]) -> None:
    _request_id.set(value)


@contextmanager
def bind(trace_id: Optional[str] = None, request_id: Optional[str] = None) -> Iterator[str]:
    """在代码块内绑定 trace/request，退出后自动还原。"""
    tid = trace_id or new_trace_id()
    trace_token = _trace_id.set(tid)
    req_token = _request_id.set(request_id) if request_id is not None else None
    try:
        yield tid
    finally:
        _trace_id.reset(trace_token)
        if req_token is not None:
            _request_id.reset(req_token)
