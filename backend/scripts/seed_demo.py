"""演示数据种子脚本（M3 补丁：根治「交付库带着开发期脏数据」）。

背景：M0–M2 交付的 `data/affairs.db` 里留着验收脚本的残留（「网页验收-季度报告-m5jl1」
「对拍用事务」之类），M3 的「无数据不编造」验收一上来就会拿这些假事务当真事讨论。

约定：**交付库永远是空库**，需要演示时跑本脚本。
    ./.venv/Scripts/python.exe scripts/seed_demo.py            # 灌入演示数据
    ./.venv/Scripts/python.exe scripts/seed_demo.py --clear    # 只清理，不灌
    ./.venv/Scripts/python.exe scripts/seed_demo.py --reset    # 先清后灌

数据一律以「【演示】」开头，只清这些，绝不碰用户真实数据。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from sqlalchemy import text  # noqa: E402

from app import create_app  # noqa: E402
from core import timeutil  # noqa: E402
from core.config import Settings  # noqa: E402
from gateway.schemas import Actor  # noqa: E402

SEED_PREFIX = "【演示】"
SEED_ACTOR = Actor(type="user", id="seed_demo")


def _iso(dt) -> str:
    return timeutil.to_iso(dt)


def build_samples(now) -> list[dict[str, Any]]:
    """11 条样例：覆盖 A/B/C/D 等级、三个分类、标签、子事务、逾期、已完成、置顶。

    刻意留一条「无标签无子事务」和一条「已过期」，用来验 AI 在信息不全时
    该说「未查询到」而不是编造。所有标题都带【演示】前缀，便于一键清理。
    """
    return [
        {
            "title": f"{SEED_PREFIX}提交 Q4 季度报告",
            "level": "A", "category": "工作",
            "start_at": _iso(now - timedelta(days=2)),
            "end_at": _iso(now + timedelta(days=1, hours=6)),
            "remark": "需财务部提供营收明细，附录含同比分析",
            "tags": ["汇报", "重要"],
            "pinned": True,
            "subtasks": [
                {"title": "收集各部门数据", "is_done": True},
                {"title": "撰写正文", "is_done": False},
                {"title": "内部评审", "is_done": False},
            ],
        },
        {
            "title": f"{SEED_PREFIX}客户续约谈判",
            "level": "A", "category": "工作",
            "start_at": _iso(now + timedelta(hours=3)),
            "end_at": _iso(now + timedelta(days=3)),
            "remark": "对方关注 SLA 与响应时效，底线是保持现有折扣",
            "tags": ["客户", "重要"],
        },
        {
            "title": f"{SEED_PREFIX}体检预约",
            "level": "B", "category": "生活",
            "start_at": _iso(now + timedelta(days=4)),
            "end_at": _iso(now + timedelta(days=4, hours=2)),
            "tags": ["健康"],
            "subtasks": [{"title": "空腹 8 小时", "is_done": False}],
        },
        {
            "title": f"{SEED_PREFIX}整理年度照片",
            "level": "D", "category": "生活",
            "start_at": _iso(now + timedelta(days=10)),
            "end_at": _iso(now + timedelta(days=20)),
        },
        {
            "title": f"{SEED_PREFIX}修复登录页偶发白屏",
            "level": "B", "category": "工作",
            "start_at": _iso(now - timedelta(days=1)),
            "end_at": _iso(now + timedelta(hours=8)),
            "remark": "疑似 token 刷新竞态，需要补一条并发用例",
            "tags": ["缺陷"],
            "subtasks": [
                {"title": "复现并抓取日志", "is_done": True},
                {"title": "定位刷新时序", "is_done": False},
            ],
        },
        {
            "title": f"{SEED_PREFIX}缴纳物业费",
            "level": "C", "category": "生活",
            "start_at": _iso(now - timedelta(days=3)),
            "end_at": _iso(now - timedelta(hours=5)),  # 已逾期，验「快逾期」看板
            "tags": ["账单"],
        },
        {
            "title": f"{SEED_PREFIX}读完《数据密集型应用系统设计》",
            "level": "C", "category": "生活",
            "start_at": _iso(now - timedelta(days=30)),
            "end_at": _iso(now + timedelta(days=30)),
            "tags": ["学习"],
        },
        {
            "title": f"{SEED_PREFIX}更新团队值班表",
            "level": "C", "category": "杂项",
            "start_at": _iso(now + timedelta(days=1)),
            "end_at": _iso(now + timedelta(days=2)),
            "tags": ["行政"],
        },
        {
            "title": f"{SEED_PREFIX}采购会议室白板笔",
            "level": "D", "category": "杂项",
            "start_at": _iso(now + timedelta(days=2)),
            "end_at": _iso(now + timedelta(days=5)),
        },
        {
            "title": f"{SEED_PREFIX}归档上季度合同",
            "level": "B", "category": "工作",
            "start_at": _iso(now - timedelta(days=20)),
            "end_at": _iso(now - timedelta(days=15)),
            "tags": ["文档"],
        },
        {
            "title": f"{SEED_PREFIX}周末爬山",
            "level": "D", "category": "生活",
            "start_at": _iso(now + timedelta(days=6)),
            "end_at": _iso(now + timedelta(days=6, hours=6)),
            "tags": ["休息"],
        },
    ]


async def clear_seed_data(container) -> int:
    """物理删除所有【演示】事务（含回收站），返回删除条数。只碰带前缀的。"""
    async with container.database.session() as session:
        rows = (
            await session.execute(
                text("SELECT id FROM affairs WHERE title LIKE :p"), {"p": f"{SEED_PREFIX}%"}
            )
        ).scalars().all()
        ids = list(rows)
    if not ids:
        return 0
    env = await container.gateway.invoke(
        "affair.delete",
        {"ids": ids, "hard": True, "reason": "清理演示数据"},
        SEED_ACTOR,
    )
    if not env.ok:
        raise SystemExit(f"清理失败：{env.error}")
    return len(env.data.get("deleted", []))


async def seed(container) -> dict[str, int]:
    now = container.clock.now_utc()
    created = done = 0
    for sample in build_samples(now):
        env = await container.gateway.invoke("affair.create", sample, SEED_ACTOR)
        if not env.ok:
            print(f"  ! 创建失败：{sample['title']} -> {env.error}", file=sys.stderr)
            continue
        created += 1
        # 把「已归档上季度合同」勾完成，让看板有完成态样本
        if sample["title"].endswith("归档上季度合同"):
            await container.gateway.invoke(
                "affair.set_done", {"id": env.data["id"], "done": True}, SEED_ACTOR
            )
            done += 1
    return {"created": created, "completed": done}


async def main_async(args: argparse.Namespace) -> int:
    settings = Settings()
    app = create_app(settings)
    container = app.state.container
    await container.startup()
    try:
        if args.clear or args.reset:
            removed = await clear_seed_data(container)
            print(f"已清理演示事务：{removed} 条")
            if args.clear and not args.reset:
                return 0

        stats = await seed(container)
        total = await container.gateway.invoke(
            "affair.stats", {"days": 30}, SEED_ACTOR
        )
        print(f"已创建演示事务：{stats['created']} 条（其中已完成 {stats['completed']} 条）")
        if total.ok:
            print(f"当前库内事务总数（含历史）：{total.data.get('total', '未知')}")
        print("提示：需要清空时执行  scripts/seed_demo.py --clear")
        return 0
    finally:
        await container.shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description="事务管家演示数据种子")
    parser.add_argument("--clear", action="store_true", help="只清理【演示】数据")
    parser.add_argument("--reset", action="store_true", help="先清理再灌入")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
