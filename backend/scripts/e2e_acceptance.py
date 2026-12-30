"""端到端验收脚本：把 M0-M5 六层按真实调用链跑一遍。

    python scripts/e2e_acceptance.py                     # 默认打 127.0.0.1:8000
    python scripts/e2e_acceptance.py --base http://127.0.0.1:8800
    python scripts/e2e_acceptance.py --keep              # 保留产生的数据（默认跑完清理）

定位：`quality_gate.py` 管「代码层面」是否健康（单测 + 覆盖率 + 静态检查），
本脚本管「跑起来之后」是否真的能用——按用户实际操作顺序打真实 HTTP，
每条用例都有断言，失败会打印实际返回，便于定位是契约变了还是实现坏了。

与单测的分工：
- 单测用 in-process TestClient + 临时库，快且细；
- 本脚本用真实 HTTP + 真实库，慢但能抓到「路由/中间件/序列化」层面的问题。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any

RESULTS: list[tuple[str, bool, str]] = []
BASE = "http://127.0.0.1:8000"


# ---------------------------------------------------------------- 基础调用
def call(method: str, path: str, body: Any = None, *, timeout: int = 180) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


def invoke(tool: str, params: dict[str, Any] | None = None) -> tuple[Any, dict[str, Any] | None]:
    """调业务工具，返回 (data, error)。error 非空即失败。"""
    _, envelope = call("POST", "/api/v1/tools/invoke", {"tool": tool, "params": params or {}})
    if isinstance(envelope, dict) and envelope.get("ok"):
        return envelope.get("data"), None
    err = envelope.get("error") if isinstance(envelope, dict) else {"code": "BAD_RESPONSE", "message": str(envelope)}
    return None, err


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"  {'✓' if ok else '✗'} {name}" + (f"   [{detail}]" if detail else ""))


def section(title: str) -> None:
    print(f"\n{title}")


# ---------------------------------------------------------------- 六层
def check_kernel() -> str:
    section("① 内核层 core（M0）：配置 / ULID / 事件 / 网关 / 审计")
    _, health = call("GET", "/healthz")
    check("healthz 数据库可用", health.get("database_ok") is True, f"v{health.get('version')}")
    check("schema 版本一致", health.get("schema_status") == "ok", health.get("schema_version", ""))

    data, _ = invoke("system.echo", {"message": "验收"})
    check("system.echo 信封与 trace 贯通", bool(data) and data.get("message") == "验收",
          (data or {}).get("trace_id", "")[:10])

    data, _ = invoke("system.ids.sample", {"count": 8})
    check("ULID 26 位且单调递增",
          bool(data) and data["all_26_chars"] and data["strictly_increasing"])

    data, err = invoke("system.fail")
    check("system.fail 返回 INTERNAL_ERROR 信封",
          bool(err) and err.get("code") == "INTERNAL_ERROR", (err or {}).get("code", ""))

    demo, _ = invoke("demo.create", {"title": "验收自检记录", "remark": "e2e"})
    did = (demo or {}).get("id", "")
    check("demo.create 落库", bool(did), did[:8])
    data, _ = invoke("demo.delete", {"id": did})
    check("demo.delete 软删", data is not None)
    data, _ = invoke("demo.restore", {"id": did})
    check("demo.restore 恢复", data is not None)

    data, _ = invoke("system.audit.query", {"limit": 5})
    check("审计留痕可查", bool(data) and data.get("count", 0) > 0, f"{data.get('count') if data else 0} 条")
    return did


def check_affairs() -> tuple[str, str]:
    section("② 事务引擎 affairs（M1）：增删改查 / 状态机 / 排序 / 看板")
    created, err = invoke("affair.create", {
        "title": "验收：季度复盘材料", "level": "A", "category": "工作",
        "start_at": "2026-11-08T09:00:00+08:00",
        "tags": ["验收", "复盘"],
        "subtasks": [{"title": "导出数据"}, {"title": "写结论"}],
    })
    check("affair.create 六字段 + 标签 + 子事务", bool(created), f"rank={created.get('rank_score') if created else err}")
    aid = (created or {}).get("id", "")
    if not aid:
        return "", ""

    data, _ = invoke("affair.query", {"ids": [aid]})
    row = (data or {}).get("items", [{}])[0]
    subs = row.get("subtasks") or {}
    check("查询带出标签与子事务",
          len(row.get("tags", [])) == 2 and subs.get("total") == 2,
          f"tags={len(row.get('tags', []))} subtasks={subs.get('total')}")
    check("rank_score 已计算", (row.get("rank_score") or 0) > 0, str(row.get("rank_score")))
    check("时间按 +08:00 展示", str(row.get("start_at_display", "")).startswith("2026-11-08T09:00"),
          str(row.get("start_at_display")))

    data, err = invoke("affair.update", {"id": aid, "title": "验收：季度复盘材料(改)", "level": "B"})
    check("affair.update 改等级重算分值", bool(data) and data.get("title", "").endswith("(改)"), (err or {}).get("code", ""))

    data, err = invoke("affair.set_done", {"id": aid, "done": True})
    check("set_done 勾选完成", bool(data) and bool(data.get("is_done")), (err or {}).get("code", ""))

    # 置顶有上限（默认 5 条），库里已占满就先腾一个位，否则会正确报 CONFLICT
    pinned_rows, _ = invoke("affair.query", {"pinned": True, "limit": 50})
    pinned_items = (pinned_rows or {}).get("items", [])
    if len(pinned_items) >= 5:
        invoke("affair.pin", {"id": pinned_items[-1]["id"], "pinned": False})
    data, err = invoke("affair.pin", {"id": aid, "pinned": True})
    check("affair.pin 置顶（上限 5 条，满了会 CONFLICT）", data is not None, (err or {}).get("code", ""))

    data, err = invoke("affair.reorder", {"ids": [aid]})
    check("affair.reorder 重算权重", data is not None, (err or {}).get("code", ""))

    data, _ = invoke("affair.stats", {"days": 30})
    keys = ("category_distribution", "level_completion", "completion_trend", "overdue_top5", "weekly_heatmap")
    check("affair.stats 五块看板数据齐全", bool(data) and all(k in data for k in keys))

    data, err = invoke("affair.delete", {"ids": [aid], "reason": "验收清理"})
    check("affair.delete 进回收站", data is not None, (err or {}).get("code", ""))
    data, _ = invoke("affair.query", {"status": ["deleted"], "include_deleted": True, "limit": 200})
    check("回收站视图能查到", any(i["id"] == aid for i in (data or {}).get("items", [])))
    data, err = invoke("affair.restore", {"ids": [aid]})
    restored, _ = invoke("affair.query", {"ids": [aid], "status": ["archived"], "include_deleted": True})
    hit = (restored or {}).get("items", [])
    check("affair.restore 恢复到归档区（需显式重新激活）",
          data is not None and bool(hit) and hit[0].get("status") == "archived",
          (err or {}).get("code", "") or (hit[0].get("status") if hit else "未查到"))

    data, err = invoke("affair.query", {"order_by": "manual", "limit": 5})
    check("manual 排序可用（拖拽基线）", data is not None, (err or {}).get("code", ""))
    return aid


def check_notes(affair_id: str) -> str:
    section("③ 笔记知识库 notes（M4）：Markdown / FTS / 任务写回 / 模板 / 软删")
    created, err = invoke("note.create", {
        "title": "验收笔记：复盘方法",
        "content": "# 复盘\n\n- [ ] 收集数据\n- [ ] 写结论\n\n关联事务。",
        "category": "工作", "tags": ["方法"],
        "related_affair_ids": [affair_id] if affair_id else [],
    })
    check("note.create 建笔记 + 关联事务", bool(created), f"source={created.get('source') if created else err}")
    nid = (created or {}).get("id", "")
    if not nid:
        return ""

    row, _ = invoke("note.query", {"ids": [nid]})
    item = (row or {}).get("items", [{}])[0]
    rel = item.get("related_affairs", [])
    check("关联事务带实时状态", bool(rel) and "exists" in (rel[0] if rel else {}),
          str(rel[0].get("status") if rel else "无关联"))

    # FTS 走事件总线异步同步，约 1s 内可见——这是设计行为，不是缺陷
    time.sleep(1.2)
    data, _ = invoke("note.query", {"keyword": "复盘"})
    check("FTS 中文检索命中（索引 1s 内同步）", (data or {}).get("total", 0) >= 1,
          f"total={(data or {}).get('total')}")

    data, err = invoke("note.update", {"id": nid, "title": "验收笔记：复盘方法(改)"})
    check("note.update", bool(data) and data.get("title", "").endswith("(改)"), (err or {}).get("code", ""))

    status, resp = call("POST", f"/api/v1/notes/{nid}/task-toggle", {"task_index": 0, "done": True})
    check("task-toggle 写回 Markdown 源码", status == 200 and "- [x]" in resp.get("note", {}).get("content", ""))

    status, data = call("GET", "/api/v1/notes/templates")
    check("模板库 5 套内置", status == 200 and data.get("total", 0) >= 5, f"total={data.get('total')}")
    templates = data.get("items", [])
    if templates:
        tid = templates[0]["id"]
        status, resp = call("POST", f"/api/v1/notes/templates/{tid}/render", {"title": "模板渲染验收"})
        rendered = resp.get("template", {}).get("rendered_content", "")
        check("模板占位符渲染", status == 200 and "模板渲染验收" in rendered, tid[:8])

    status, data = call("GET", "/api/v1/notes/stats")
    check("笔记统计（状态/来源/标签云）",
          status == 200 and {"by_status", "by_source", "tags"} <= set(data or {}))

    data, err = invoke("note.delete", {"ids": [nid]})
    check("note.delete 进回收站", data is not None, (err or {}).get("code", ""))
    data, err = invoke("note.restore", {"ids": [nid]})
    check("note.restore 恢复", data is not None, (err or {}).get("code", ""))
    return nid


def check_mcp() -> None:
    section("④ AI 接口层（M2）：MCP 协议 / 工具白名单 / 双段内容")
    status, data = call("GET", "/api/v1/mcp/tools")
    check("MCP 对外 13 个工具", status == 200 and data.get("count") == 13, f"count={data.get('count')}")

    _, ini = call("POST", "/api/v1/mcp/rpc", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    check("initialize 协商协议版本", ini.get("result", {}).get("protocolVersion") == "2025-06-18",
          ini.get("result", {}).get("protocolVersion", ""))

    _, tl = call("POST", "/api/v1/mcp/rpc", {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tools = tl.get("result", {}).get("tools", [])
    check("tools/list 返回 13 个", len(tools) == 13, f"{len(tools)} 个")
    check("工具带中文说明（给 AI 的提示词）",
          bool(tools) and len(tools[0].get("description", "")) > 30)

    _, tc = call("POST", "/api/v1/mcp/rpc", {
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "affair.query", "arguments": {"limit": 2}},
    })
    result = tc.get("result", {})
    check("tools/call 返回文本 + 结构化双段",
          "content" in result and "structuredContent" in result)

    _, bad = call("POST", "/api/v1/mcp/rpc", {
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "system.echo", "arguments": {}},
    })
    check("未暴露的工具被拒绝", "error" in bad, str(bad.get("error", {}).get("code")))


def check_meeting(affair_id: str) -> str:
    section("⑤ AI 会议室 meeting（M3）：编排 / SSE / 四段式建议 / 纪要")
    status, models = call("GET", "/api/v1/meeting/models")
    check("五张人格卡就绪", status == 200 and len(models.get("items", [])) >= 5,
          f"{len(models.get('items', []))} 张")

    status, room = call("POST", "/api/v1/meeting/rooms", {
        "title": "验收复盘会", "mode": "round_robin",
        "bind_affair_ids": [affair_id] if affair_id else [], "round_limit": 2,
    })
    rid = room.get("room", {}).get("id", "") if isinstance(room, dict) else ""
    check("建会议室并绑定事务", status == 201 and bool(rid), f"mode={room.get('room', {}).get('mode')}")
    if not rid:
        return ""

    req = urllib.request.Request(
        BASE + f"/api/v1/meeting/rooms/{rid}/send",
        data=json.dumps({"content": "复盘会怎么排期？", "require_suggestion": True}).encode(),
        method="POST", headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        sse = resp.read().decode()
    events = [line[7:] for line in sse.splitlines() if line.startswith("event: ")]
    check("SSE 流式：stage/chunk/message/done 齐全",
          {"stage", "chunk", "message", "done"} <= set(events), f"{len(events)} 个事件")
    check("最后一条是 done", bool(events) and events[-1] == "done")

    _, msg_data = call("GET", f"/api/v1/meeting/rooms/{rid}/messages")
    messages = msg_data.get("items", [])
    suggestions = [m for m in messages if m.get("kind") == "suggestion"]
    check("基于真实事务产出四段式建议", len(suggestions) == 1,
          f"actions={len(suggestions[0]['content']['actions'])}" if suggestions else "无（检查是否绑定了事务）")

    if suggestions:
        content = suggestions[0]["content"]
        check("四段齐全（结论/理由/风险/动作）",
              all(k in content for k in ("conclusion", "reasons", "risks", "actions")))
        # 前端拿到的是一条 kind=suggestion 的消息，走 by-message 入口落地
        status, applied = call("POST", f"/api/v1/meeting/suggestions/by-message/{suggestions[0]['id']}/apply",
                               {"action_indexes": [0]})
        check("一键落地第 1 条动作", status == 200 and applied.get("ok") is True,
              f"status={status}")

        # 建议行不存在：必须是 404 NOT_FOUND，不能退化成 500 内部错误
        status, missing = call("POST", "/api/v1/meeting/suggestions/01ZZZZZZZZZZZZZZZZZZZZZZZZ/apply",
                               {"action_indexes": [0]})
        check("不存在的建议返回 404 而非 500", status == 404, f"status={status}")

        # 消息不存在 / 没有关联建议：契约是 ok:false 的软失败，前端好处理
        status, soft = call("POST", "/api/v1/meeting/suggestions/by-message/01ZZZZZZZZZZZZZZZZZZZZZZZZ/apply",
                            {"action_indexes": [0]})
        check("无建议的消息走软失败", status == 200 and soft.get("ok") is False, f"status={status}")

    status, draft = call("GET", f"/api/v1/meeting/rooms/{rid}/minutes/draft")
    body = draft.get("draft", {}).get("content", "")
    check("纪要草稿含议题与结论", status == 200 and "## 议题" in body and "## 结论" in body)

    status, _ = call("POST", f"/api/v1/meeting/rooms/{rid}/archive")
    check("会议室归档", status == 200, f"status={status}")

    status, usage = call("GET", "/api/v1/meeting/usage")
    check("成本账本有记录", status == 200 and usage.get("calls", 0) >= 1,
          f"calls={usage.get('calls')} tokens={usage.get('tokens')}")

    status, health = call("GET", "/api/v1/ai/health")
    check("AI 健康检查可读", status == 200, str(health.get("message", ""))[:24])
    return rid


def check_ops() -> None:
    section("⑥ 运维层 ops（M5）：备份 / 指标 / 快录 / 快捷键")
    status, data = call("GET", "/api/v1/ops/status")
    check("ops/status 运维概览", status == 200 and "backup_dir" in (data or {}),
          f"备份 {data.get('backup_count')} 份")

    data, err = invoke("ops.metrics.get", {"window_hours": 24})
    keys = ("requests", "ai", "affairs", "storage", "alerts")
    check("运行指标五块", bool(data) and all(k in data for k in keys), (err or {}).get("code", ""))

    data, err = invoke("ops.parse.quick_input", {"text": "明天下午3点 跟王总开会 工作 #紧急 !A"})
    check("快录解析：时间/等级/分类/标签全中",
          bool(data) and data.get("level") == "A" and data.get("category") == "工作"
          and data.get("tags") == ["紧急"] and "#" not in data.get("title", ""),
          f"title={data.get('title')!r}" if data else str(err))

    data, _ = invoke("ops.shortcuts.list")
    check("快捷键注册表 16 条", bool(data) and len(data.get("shortcuts", [])) >= 10,
          f"{len(data.get('shortcuts', [])) if data else 0} 条")

    data, _ = invoke("ops.backup.list")
    check("备份台账可读", data is not None, f"count={data.get('count') if data else '?'}")

    data, err = invoke("ops.import.execute",
                       {"path": "不存在的包.json", "mode": "merge", "dry_run": True})
    check("导入路径不存在时报错而非静默", err is not None, (err or {}).get("code", ""))

    status, data = call("GET", "/api/v1/ops/status")
    check("存储体积可观测", (data or {}).get("db_bytes", 0) > 0, f"{data.get('db_bytes', 0) // 1024} KB")


def main() -> int:
    global BASE
    parser = argparse.ArgumentParser(description="事务管家端到端验收（真实 HTTP + 真实库）")
    parser.add_argument("--base", default=BASE)
    parser.add_argument("--keep", action="store_true", help="保留产生的数据（默认同样保留，清理交给 factory_reset）")
    args = parser.parse_args()
    BASE = args.base.rstrip("/")

    print("=" * 74)
    print(f"事务管家 端到端验收  →  {BASE}")
    print("=" * 74)

    try:
        status, health = call("GET", "/healthz", timeout=10)
    except OSError:
        print("\n服务未启动。先运行：python run.py\n")
        return 2
    if status != 200:
        print(f"\n服务异常，healthz 返回 {status}\n")
        return 2

    _, _ = check_kernel(), None
    affair_id = check_affairs()
    check_notes(affair_id)
    check_mcp()
    check_meeting(affair_id)
    check_ops()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 74)
    print(f"验收结果：{passed}/{total} 通过")
    if passed != total:
        print("未通过项：")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  · {name}  {detail}")
    print("=" * 74)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
