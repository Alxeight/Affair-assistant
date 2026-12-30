"""运维层（ops，M5 / FR-OPS-01~04）。

导入本包即注册 ops.* 工具。包内模块职责：
    backup.py    备份包构建 / 校验 / 导入 / 保留策略（不 import 业务模型）
    metrics.py   运行指标聚合（带 60s 缓存与事件失效）
    parser.py    快捷录入自然语言解析（纯函数）
    shortcuts.py 快捷键唯一真源与生效裁决
    tools.py     6 个 ops.* 工具注册
    cli.py       命令行：备份 / 列表 / 恢复 / 导出 / 导入 / 演练
"""

from __future__ import annotations

from . import tools as _tools  # noqa: F401  导入即注册
from .backup import BackupError, BackupService, compute_checksum, load_package
from .metrics import MetricsService, invalidate_cache
from .parser import ParseResult, parse_quick_input

__all__ = [
    "BackupError",
    "BackupService",
    "MetricsService",
    "ParseResult",
    "compute_checksum",
    "invalidate_cache",
    "load_package",
    "parse_quick_input",
]
