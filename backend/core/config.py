"""配置中心：.env + config.yaml 两层合并（FR-CORE-01）。

优先级：环境变量 > config.yaml > 代码默认值。
禁止在业务代码里硬编码任何可配置项，统一走 get_settings()。
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent          # backend/
PROJECT_DATA_DIR = BASE_DIR / "data"
PROJECT_LOG_DIR = BASE_DIR / "logs"


class Settings(BaseSettings):
    """全部可配置项，默认值与 02 文档 §4 保持一致。"""

    model_config = SettingsConfigDict(
        env_file=(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---- 应用 ----
    app_name: str = "事务管家内核层"
    app_version: str = "1.0.0"
    env: str = "dev"

    # ---- 数据库 ----
    database_url: str = f"sqlite+aiosqlite:///{(PROJECT_DATA_DIR / 'affairs.db').as_posix()}"
    sqlite_wal: bool = True
    echo_sql: bool = False
    # 测试与多实例部署用：把数据目录整体挪走（备份也跟着走），
    # 否则用例会把备份写进交付目录 data/backups，污染真实数据。
    data_dir_override: str = ""

    # ---- 时间 ----
    display_timezone: str = "Asia/Shanghai"

    # ---- 软删除 / 审计 ----
    soft_delete_retention_days: int = 30
    audit_log_retention_days: int = 90

    # ---- 网关 ----
    tool_write_rate_limit: int = 60        # 次/分钟/actor
    tool_read_rate_limit: int = 300
    idempotency_ttl_hours: int = 24

    # ---- 事件 ----
    event_log_enabled: bool = True
    event_flush_window_sec: float = 1.0

    # ---- 日志 ----
    log_level: str = "INFO"
    log_format: str = "json"               # json | console
    log_dir: str = str(PROJECT_LOG_DIR)
    log_retention_days: int = 30

    # ---- 身份（v1.0 多租户）----
    # 接口文档是否对外公开。关闭后 /docs /openapi.json 直接 404，
    # 避免把全部工具与参数结构摊给扫描器。排查时临时置 true。
    docs_public: bool = False
    # 本机回环地址免访问码，以固定 LOCAL_OWNER 身份进入。
    # 本地开发与单元测试依赖它；**生产必须置 false**，否则任何能在服务器上
    # 执行 curl 的进程都等于全库可读。部署脚本会在 .env 里写死 false。
    allow_local_owner: bool = True
    # 运维台密码的 scrypt 摘要（部署脚本生成，只显示一次）
    ops_password_hash: str = ""
    ops_session_ttl_minutes: int = 120
    # 用户级 AI Key 的加密主密钥（AES-256-GCM）
    ai_key_secret: str = ""

    # ---- 迁移 ----
    auto_migrate: bool = False             # 恒为 false，禁止自动迁移
    skip_migration_check: bool = False     # 仅测试用

    # ---- 鉴权（M5 / D4 双 token）----
    # 两个变量都为空 → 服务强制只监听 127.0.0.1（本机免鉴权，方便单机使用）。
    # 只要设置了任一 token → 所有请求必须带 Authorization: Bearer <token>。
    api_token: str = ""                    # 人类钥匙：全权（含硬删除 / system.* / 备份恢复）
    agent_token: str = ""                  # AI 钥匙：禁 system.* 与硬删除
    auth_enabled: bool = True              # 关闭后完全按自报身份（仅限排障，禁止公网）

    # ---- 运维 ops（M5 / FR-OPS）----
    backup_enabled: bool = True
    backup_cron: str = "0 3 * * *"
    backup_retention_count: int = 7
    backup_on_startup: bool = True         # 启动时若无当日快照则补一份
    slow_query_ms: int = 200
    metrics_error_rate_alert: float = 0.05
    metrics_p95_alert_ms: int = 300
    ai_cost_monthly_alert: float = 50.0
    quick_input_confidence_min: float = 0.6
    pin_max_count: int = 5
    sort_weight_step: int = 1000
    ci_coverage_min: float = 0.70

    # ---- 开发便利 ----
    # 便携测试工具走 file:// 打开，Origin 为 null；默认只放行本机来源。
    # 需要额外来源时用逗号分隔，禁止再写 "*"（M5 收紧）。
    cors_origins: str = (
        "http://127.0.0.1:8000,http://localhost:8000,"
        "http://127.0.0.1:5173,http://localhost:5173,null"
    )

    # ---- 事务引擎 affairs（模块规格 03 §6）----
    hide_empty_category: bool = True
    default_level: str = "C"
    default_category: str = "杂项"
    default_duration_hours: int = 24       # 未指定 end_at 时的默认跨度
    max_subtasks_per_affair: int = 50
    remind_end_24h: bool = True
    remind_end_1h: bool = True
    remind_overdue: bool = True
    remind_start: bool = True
    quiet_hours: str = "23:00-08:00"       # 静默时段，浏览器通知降级为站内
    reminder_scan_interval_sec: int = 60
    reminder_autostart: bool = True        # 测试置 False：只留显式 scan_once()，杜绝后台并发干扰
    fts_update_window_sec: float = 1.0    # 索引异步批处理窗口
    tag_auto_cleanup_days: int = 30
    dashboard_cache_ttl_sec: int = 60

    # ---- AI 会议室 meeting（模块规格 04 §5）----
    ai_room_token_budget: int = 50000     # 单会话 token 预算
    max_context_tokens: int = 8000        # 单请求上下文上限
    max_context_messages: int = 20        # 上下文携带消息条数
    max_tool_calls_per_turn: int = 3      # 单轮最多工具调用次数
    ai_min_call_interval_ms: int = 800    # 同室同模型最小调用间隔
    ai_dedup_window_sec: int = 5          # 请求去重窗口
    ai_degrade_failure_threshold: int = 3 # 连续失败降级阈值
    ai_default_provider: str = "mock"     # 默认 Provider
    ai_stream_enabled: bool = True        # 是否流式输出
    meeting_max_participants: int = 8      # 单会议室参与者上限
    debate_max_rounds: int = 5            # 辩论模式最大轮数

    # ---- 笔记知识库 notes（模块规格 05 §6）----
    note_autosave_interval_sec: int = 2           # 自动保存间隔（前端防抖参考，服务端仅下发）
    note_preview_debounce_ms: int = 200           # 预览防抖
    note_max_related_affairs: int = 20            # 单笔记最多关联事务数
    note_max_content_length: int = 200000         # 正文最大字符数
    note_template_recommend_count: int = 3        # 推荐模板展示数
    note_status_refresh_hours: int = 24           # 关联事务状态兜底全量刷新周期
    note_excerpt_length: int = 80                 # 列表摘要长度
    note_long_text_threshold: int = 10000         # 长文分块渲染阈值
    note_fts_update_window_sec: float = 1.0       # 笔记 FTS 索引批处理窗口

    # ---- AI 云端直连（管理台写入 .env，严禁落库）----
    ai_base_url: str = ""                 # OpenAI 兼容端点，如 https://api.deepseek.com/v1
    ai_api_key: str = ""                  # 仅存 .env；数据库只存变量名 ai_key_ref
    ai_model_name: str = ""               # 如 deepseek-chat
    ai_cost_per_1k_in: float = 0.0        # 输入费率（元/千token），用于成本核算
    ai_cost_per_1k_out: float = 0.0       # 输出费率（元/千token）

    # ---- 租户级 AI Key（v1.0）----
    # True：用户必须自己填 Key 才能开会议室（需求：按用户单独开启）；
    # False：没填就回落服务器全局 Key（单机自建省事模式）。
    meeting_require_user_key: bool = True
    ai_key_verify_url: bool = True        # 保存 Key 时是否顺带探活（自动填 base_url 生效）

    @property
    def data_dir(self) -> Path:
        if self.data_dir_override:
            return Path(self.data_dir_override)
        return PROJECT_DATA_DIR

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def log_path(self) -> Path:
        return Path(self.log_dir)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.log_path.mkdir(parents=True, exist_ok=True)


def _load_yaml_overrides(base_dir: Path) -> dict[str, Any]:
    """config.yaml 作为第二层覆盖；不存在则跳过。"""
    for name in ("config.yaml", "config.yml"):
        path = base_dir / name
        if path.exists():
            with path.open("r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
            if not isinstance(data, dict):
                raise ValueError(f"{path} 必须是键值映射")
            return {str(k).lower(): v for k, v in data.items()}
    return {}


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例。测试可直接 new Settings(...) 构造独立配置。"""
    overrides = _load_yaml_overrides(BASE_DIR)
    settings = Settings(**overrides) if overrides else Settings()
    settings.ensure_dirs()
    return settings


def reset_settings_cache() -> None:
    get_settings.cache_clear()
