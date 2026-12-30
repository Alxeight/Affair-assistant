"""M0 自检包：导入即完成工具注册。"""

from . import models, tools  # noqa: F401

__all__ = ["models", "tools"]
