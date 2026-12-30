"""MockProvider 规则引擎（FR-AI-01 §3.1.3，关键设计）。

铁律：AI 的认知必须来自真实数据。
- 上下文为空 → 必须说「未查询到相关事务，无法给出针对性建议」，禁止编造事务标题；
- 上下文非空 → 按本人格卡的职责挑选字段，套句式模板输出，引用真实标题/等级/剩余时间。

输入的 affairs 是 orchestrator 经 ToolGateway 调 affair.query 得到的真实数据
（Brief 由其视图字段构造），本模块不做任何数据库访问。
"""

from __future__ import annotations

from dataclasses import dataclass

EMPTY_REPLY = "未查询到相关事务，无法给出针对性建议。请先创建事务，或在会议室绑定相关事务后再让我发言。"


@dataclass
class AffairBrief:
    """affair.query 返回项的精简投影（字段与工具返回同构）。"""

    id: str
    title: str
    level: str
    status: str
    progress: int
    hours_left: float
    category: str = ""
    subtasks: dict | None = None

    @property
    def urgency(self) -> float:
        """紧急度：等级权重 / 剩余时间，用于挑选讨论焦点。"""
        level_w = {"A": 4.0, "B": 3.0, "C": 2.0, "D": 1.0}.get(self.level, 2.0)
        hours = max(self.hours_left, 0.5)
        return level_w / hours

    def brief_line(self) -> str:
        st = self.subtasks or {"total": 0, "done": 0}
        sub = f" · 子事务 {st['done']}/{st['total']}" if st.get("total") else ""
        return (
            f"[{self.level}级] {self.title}（{self.category} · 剩余 "
            f"{self.hours_left:.0f}h · 进度 {self.progress}%{sub}）"
        )


def _top(affairs: list[AffairBrief], key) -> AffairBrief | None:
    live = [a for a in affairs if a.status in ("pending", "active")]
    pool = live or affairs
    return max(pool, key=key) if pool else None


# ---------------------------------------------------------------- 各角色规则
def _planner(affairs: list[AffairBrief], history: list[dict], topic: str) -> str:
    focus = _top(affairs, key=lambda a: a.urgency)
    lines = [f"围绕议题「{topic}」，当前最值得排期的是：{focus.brief_line()}。"]
    lines.append("建议拆为以下步骤：")
    steps = [
        f"1. 先确认「{focus.title}」的验收口径与阻塞点（约 0.5h）；",
        f"2. 按依赖顺序处理——它的进度目前 {focus.progress}%，",
    ]
    if focus.subtasks and focus.subtasks.get("total"):
        gap = focus.subtasks["total"] - focus.subtasks["done"]
        steps.append(f"   子事务还差 {gap} 项未完成，优先补齐缺口；")
    steps.append(
        f"3. 给出整体时间盒：按剩余 {focus.hours_left:.0f} 小时倒排，建议 60% 工时给核心路径；"
    )
    steps.append("4. 每完成一步回来同步一次，我帮你重排后续依赖。")
    lines.extend(steps)
    return "\n".join(lines)


def _executor(affairs: list[AffairBrief], history: list[dict], topic: str) -> str:
    def gap(a: AffairBrief) -> float:
        st = a.subtasks or {"total": 0, "done": 0}
        return (st["total"] - st["done"]) * 10 + (100 - a.progress)

    focus = _top(affairs, key=gap)
    action = f"打开「{focus.title}」，把它的下一步写成一句可勾选的子事务"
    if focus.subtasks and focus.subtasks["total"] - focus.subtasks["done"] > 0:
        action = f"从「{focus.title}」未完成的子事务里挑最简单的一条，现在做完它"
    return (
        f"别讨论了，动手：{action}。\n"
        f"30 分钟内能完成的最小动作就这一个——进度 {focus.progress}%，"
        f"做完立即回来打勾，其余的事之后再说。"
    )


def _risk_officer(affairs: list[AffairBrief], history: list[dict], topic: str) -> str:
    risky = [a for a in affairs if a.level == "A" and a.hours_left <= 72]
    risky.sort(key=lambda a: a.hours_left)
    focus = risky[0] if risky else _top(affairs, key=lambda a: a.urgency)
    lines = [f"我对当前方案有三个担心，最要紧的是「{focus.title}」："]
    lines.append(
        f"1. 如果剩余 {focus.hours_left:.0f} 小时内投入不足，它会直接逾期——"
        f"早期信号是明天结束时进度仍低于 {max(focus.progress, 40)}%；"
    )
    lines.append("2. 如果它依赖的上游（数据/他人/环境）发生变更，工时可能翻倍——早期信号是今天出现第一次返工；")
    lines.append("3. 如果只测了理想路径，边界条件会在交付时集中爆发——早期信号是测试用例数明显少于子事务数。")
    lines.append("触发任一信号就停下来重新评估，别硬推。")
    return "\n".join(lines)


def _recorder(affairs: list[AffairBrief], history: list[dict], topic: str) -> str:
    said = [
        f"{m.get('sender_role', '?')}：{m.get('content', '')[:60]}"
        for m in history[-12:]
        if m.get("kind") == "text" and m.get("sender_role") != "recorder"
    ]
    lines = [f"「{topic}」目前的讨论归纳："]
    if said:
        lines.append(f"已交换 {len(said)} 条观点，要点如下——")
        lines.extend(f"· {s}" for s in said[:5])
    else:
        lines.append("尚无有效发言，等待各方表态。")
    if affairs:
        lines.append(f"数据面上共绑定/检索到 {len(affairs)} 条事务，焦点是：{_top(affairs, key=lambda a: a.urgency).brief_line()}。")
    lines.append("未达成一致的点请各方继续表态，我不做裁决。")
    return "\n".join(lines)


def _skeptic(affairs: list[AffairBrief], history: list[dict], topic: str) -> str:
    others = [
        m for m in history[-12:]
        if m.get("kind") == "text" and m.get("sender_role") not in (None, "skeptic", "host")
    ]
    if others:
        last = others[-1]
        target = f"{last.get('sender_role')} 刚才的结论「{last.get('content', '')[:50]}」"
    elif affairs:
        focus = _top(affairs, key=lambda a: a.urgency)
        target = f"「{focus.title} 紧急优先」这个默认排序"
    else:
        target = "当前讨论的默认前提"
    return (
        f"我提一个相反的假设：{target}可能不成立。\n"
        "如果它不成立，我们此刻投入的优先级就整体错了。"
        "验证成本最低的实验：只花 15 分钟，找该结论依赖的一个最脆弱假设，"
        "用一条真实数据或一次实际操作去证伪它——证伪成功，方向需要重排。"
    )


_RULES = {
    "planner": _planner,
    "executor": _executor,
    "risk_officer": _risk_officer,
    "recorder": _recorder,
    "skeptic": _skeptic,
}


def mock_reply(
    role: str,
    *,
    affairs: list[AffairBrief],
    history: list[dict],
    topic: str,
) -> str:
    """按人格卡规则生成回复。context_empty 分支硬编码 EMPTY_REPLY（规格铁律）。"""
    if role not in _RULES:
        role = "planner"
    if not affairs and role != "recorder":
        return EMPTY_REPLY
    if role == "recorder" and not affairs and not history:
        return EMPTY_REPLY
    return _RULES[role](affairs, history, topic)
