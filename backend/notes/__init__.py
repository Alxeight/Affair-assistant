"""笔记知识库包（M4）。import 即注册 note.* 六工具，并挂载 FTS / 快照同步两个后台组件。"""

from __future__ import annotations

from . import models  # noqa: F401  确保表注册进 Base.metadata
from . import tools  # noqa: F401  导入即注册工具

__all__ = ["models", "tools"]
