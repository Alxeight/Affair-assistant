"""排行榜加权评分（FR-T-04 §3.4）。

纯函数模块：不碰数据库、不碰时钟，输入数值输出分值。
前端原型 kernel.js 中的评分公式与本文件必须保持同构——
两边用同一批边界值（0/24/72/168h）做契约测试，防止口径漂移。

公式：
    score = LEVEL_WEIGHT[level] * 100
          + urgency_score(hours_left)      # 剩余时间越少越紧迫
          + overdue_penalty(hours_left)    # 逾期惩罚，每满 24h +5，上限 30
          + progress_bonus(progress)       # 进行中（0<p<100）+8
    pinned → 额外 +10000（置顶区独立于排序区）
"""

from __future__ import annotations

from datetime import datetime

LEVEL_WEIGHT: dict[str, int] = {"A": 4, "B": 3, "C": 2, "D": 1}

PINNED_BONUS = 10000
FLOAT_EPSILON = 1e-6  # 规格要求：边界断言容忍浮点误差 1e-6


def hours_between(later: datetime, earlier: datetime) -> float:
    """(later - earlier) 折算小时数。end_at 与 now 都必须是 aware UTC。"""
    return (later - earlier).total_seconds() / 3600


def urgency_score(hours_left: float) -> int:
    if hours_left <= 0:
        return 60
    if hours_left <= 24:
        return 50
    if hours_left <= 72:
        return 35
    if hours_left <= 168:
        return 20
    return 10


def overdue_penalty(hours_left: float) -> int:
    if hours_left > 0:
        return 0
    return min(30, int(abs(hours_left) // 24) * 5)


def progress_bonus(progress: int) -> int:
    return 8 if 0 < progress < 100 else 0


def rank_score(
    *,
    level: str,
    end_at: datetime,
    now: datetime,
    progress: int = 0,
    pinned: bool = False,
) -> int:
    """单个事务的综合评分。任何状态的事务都可用本函数计算（归档件给 0 由调用方决定）。"""
    hours = hours_between(end_at, now)
    score = LEVEL_WEIGHT.get(level, 2) * 100
    score += urgency_score(hours)
    score += overdue_penalty(hours)
    score += progress_bonus(progress)
    if pinned:
        score += PINNED_BONUS
    return score


def sort_clause_desc() -> str:
    """规范排序：pinned DESC, rank_score DESC, end_at ASC, id ASC（供文档引用）。"""
    return "ORDER BY pinned DESC, rank_score DESC, end_at ASC, id ASC"
