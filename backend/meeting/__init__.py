"""综合 AI 会议室包（M3）。import 即注册六张表；工具不注册（规格 §4.3）。

模块不生产智能，只做三件事：组织智能（编排）、接通现实（网关读真数据）、
收敛结果（建议落地）。AI 的所有事务访问必须经 ToolGateway（FR-AI-05）。
"""

from __future__ import annotations

from . import models  # noqa: F401  确保表注册进 Base.metadata

__all__ = ["models"]
