"""事务引擎包（M1）。import 即注册 affair.* 工具，并挂载 FTS / 提醒两个后台组件。"""

from __future__ import annotations

from . import models  # noqa: F401  确保表注册进 Base.metadata
from . import tools  # noqa: F401  导入即注册工具

__all__ = ["models", "tools"]
