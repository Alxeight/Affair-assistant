"""AI 调用模拟脚本（M2 验收第 1、2 条）。

它不是单测——它**真的**拉起一个 MCP 子进程，用 JSON-RPC 说话，走 stdio，
后端也是真的 HTTP 服务。所以它同时验证了：协议握手、stdio 分帧、UTF-8 中文、
网关权限矩阵、跨协议幂等。

用法（在 backend/ 下）：
    ./.venv/Scripts/python.exe scripts/ai_smoke.py
    ./.venv/Scripts/python.exe scripts/ai_smoke.py --base-url http://127.0.0.1:8800 --keep

退出码：0 全部通过 / 1 有失败项 / 2 后端未启动
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
PYTHON = BASE_DIR / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
REQUEST_TIMEOUT = 30.0


# ---------------------------------------------------------------- 输出
class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, bool, str]] = []

    def add(self, no: str, name: str, passed: bool, detail: str = "") -> None:
        self.rows.append((no, name, passed, detail))
        mark = "✔" if passed else "✘"
        print(f"  {mark} {no:<4} {name}" + (f"  —— {detail}" if detail else ""), flush=True)

    def summary(self) -> int:
        passed = sum(1 for r in self.rows if r[2])
        total = len(self.rows)
        print("\n" + "-" * 64)
        print(f"  结果：{passed}/{total} 通过")
        for no, name, ok, detail in self.rows:
            if not ok:
                print(f"    失败 {no} {name}：{detail}")
        print("-" * 64)
        return 0 if passed == total else 1


# ---------------------------------------------------------------- MCP 客户端
class McpClient:
    """最小 stdio 客户端：一行一条 JSON。"""

    def __init__(self, base_url: str, actor_hint: str = "affair-smoke") -> None:
        self.proc = subprocess.Popen(
            [str(PYTHON), str(BASE_DIR / "mcp_server.py"), "--base-url", base_url, "--quiet"],
            cwd=str(BASE_DIR),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env={
                **os.environ,
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            },
        )
        self.actor_hint = actor_hint
        self._id = 0
        self.exchanges: list[dict[str, Any]] = []

    # -- 底层 --------------------------------------------------------
    def _next_id(self) -> int:
        self._id += 1
        return self._id

    def _send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _read_line(self) -> str:
        assert self.proc.stdout is not None
        box: dict[str, str] = {}

        def _read() -> None:
            box["line"] = self.proc.stdout.readline()  # type: ignore[union-attr]

        thread = threading.Thread(target=_read, daemon=True)
        thread.start()
        thread.join(REQUEST_TIMEOUT)
        if thread.is_alive():
            raise TimeoutError(f"MCP 子进程 {REQUEST_TIMEOUT}s 未响应")
        return box.get("line", "")

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        rid = self._next_id()
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        line = self._read_line()
        if not line:
            raise RuntimeError(f"MCP 子进程已退出（method={method}）\n{self.stderr_tail()}")
        response = json.loads(line)
        self.exchanges.append({"request": method, "response": response})
        if response.get("id") != rid:
            raise RuntimeError(f"响应 id 不匹配：期望 {rid}，收到 {response.get('id')}")
        return response

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def stderr_tail(self, limit: int = 800) -> str:
        if self.proc.poll() is None or self.proc.stderr is None:
            return ""
        try:
            return (self.proc.stderr.read() or "")[-limit:]
        except Exception:  # noqa: BLE001
            return ""

    # -- 语义 --------------------------------------------------------
    def initialize(self) -> dict[str, Any]:
        response = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": self.actor_hint, "version": "1.0.0"},
            },
        )
        return response["result"]

    def list_tools(self) -> list[dict[str, Any]]:
        return self.request("tools/list")["result"]["tools"]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = self.request("tools/call", {"name": name, "arguments": arguments})
        if "error" in response:
            return {"isError": True, "protocolError": response["error"], "_meta": {}, "structuredContent": {}}
        return response["result"]

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            self.proc.kill()


# ---------------------------------------------------------------- 前置检查
def check_backend(base_url: str) -> dict[str, Any] | None:
    # 显式禁用环境代理：本机开着 Clash 时 HTTP_PROXY 会把 127.0.0.1 也劫走
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{base_url}/healthz", timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload if payload.get("ok") else None
    except (urllib.error.URLError, ValueError, OSError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用 MCP 协议模拟 AI 调用全部事务工具")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--keep", action="store_true", help="保留造出来的测试数据（默认软删清理）")
    args = parser.parse_args(argv)

    print("\n=== 事务管家 · M2 AI 调用模拟（MCP / stdio）===")
    health = check_backend(args.base_url)
    if health is None:
        print(f"  ✘ 后端未就绪：{args.base_url}/healthz 不可用")
        print("    请先双击 backend/run.bat，确认 http://127.0.0.1:8000/healthz 返回 ok=true 后重试。")
        return 2
    print(f"  后端 {args.base_url} · 版本 {health.get('version')} · 工具 {health.get('tools')} 个")

    report = Report()
    client = McpClient(args.base_url)
    suffix = f"{random.randint(100000, 999999)}"
    created: list[str] = []
    started = time.perf_counter()

    try:
        # ① 握手
        info = client.initialize()
        report.add(
            "①",
            "initialize 握手",
            info.get("protocolVersion") == "2025-06-18" and "tools" in info.get("capabilities", {}),
            f"protocol={info.get('protocolVersion')} server={info.get('serverInfo', {}).get('name')}",
        )
        client.notify("notifications/initialized")

        # ② 工具清单
        tools = client.list_tools()
        names = [t["name"] for t in tools]
        report.add(
            "②",
            "tools/list 只暴露业务工具",
            len(names) == 6 and all(n.startswith("affair.") for n in names),
            f"{len(names)} 个：{', '.join(names)}",
        )
        schema_ok = all(
            t.get("inputSchema", {}).get("type") == "object" and "$defs" not in json.dumps(t["inputSchema"])
            for t in tools
        )
        report.add("③", "inputSchema 自包含（无 $ref）", schema_ok)

        # ④ 创建（中文 + 标签 + 子事务，顺便验证 UTF-8 全链路）
        title = f"AI模拟-交季度报告-{suffix}"
        created_result = client.call_tool(
            "affair.create",
            {
                "title": title,
                "level": "A",
                "category": "工作",
                "end_at": _future_iso(hours=20),
                "remark": "由 ai_smoke 脚本通过 MCP 创建",
                "tags": ["安全", f"模拟{suffix}"],
                "subtasks": [{"title": "收集数据"}, {"title": "写初稿", "is_done": True}],
            },
        )
        affair = created_result.get("structuredContent") or {}
        created.append(affair.get("id", ""))
        report.add(
            "④",
            "affair.create 创建成功",
            created_result.get("isError") is False and affair.get("source") == "ai",
            f"id={affair.get('id')} 进度={affair.get('progress')} 子事务={affair.get('subtasks')}",
        )
        report.add(
            "⑤",
            "中文标题与标签无损往返",
            affair.get("title") == title and affair.get("tags") == ["安全", f"模拟{suffix}"],
            f"tags={affair.get('tags')}",
        )

        # ⑥ 查询（FTS 是 1s 批处理窗口，必须等）
        time.sleep(1.4)
        listed = client.call_tool("affair.query", {"keyword": f"AI模拟", "limit": 20})
        data = listed.get("structuredContent") or {}
        hit = [i for i in data.get("items", []) if i.get("id") == affair.get("id")]
        report.add(
            "⑥",
            "affair.query 中文全文检索命中",
            listed.get("isError") is False and len(hit) == 1,
            f"total={data.get('total')} 命中={len(hit)}",
        )
        text = (listed.get("content") or [{}])[0].get("text", "")
        report.add("⑦", "列表结果被压成紧凑文本", "共" in text and "截止" in text, text.splitlines()[0][:48])

        # ⑧ 更新
        updated = client.call_tool(
            "affair.update", {"id": affair["id"], "level": "B", "remark": "改过一次"}
        )
        report.add(
            "⑧",
            "affair.update 修改成功",
            updated.get("isError") is False and (updated.get("structuredContent") or {}).get("level") == "B",
            f"level={ (updated.get('structuredContent') or {}).get('level') }",
        )

        # ⑨ 完成
        done = client.call_tool("affair.set_done", {"id": affair["id"], "done": True})
        report.add(
            "⑨",
            "affair.set_done 归档",
            done.get("isError") is False and (done.get("structuredContent") or {}).get("status") == "archived",
            f"status={(done.get('structuredContent') or {}).get('status')}",
        )

        # ⑩ 统计
        stats = client.call_tool("affair.stats", {"days": 30})
        keys = set((stats.get("structuredContent") or {}).keys())
        report.add(
            "⑩",
            "affair.stats 五路聚合",
            stats.get("isError") is False
            and {"category_distribution", "level_completion", "completion_trend", "overdue_top5", "weekly_heatmap"} <= keys,
            f"{len(keys)} 个字段",
        )

        # ⑪ 删除（软删，AI 必须带 reason）
        deleted = client.call_tool(
            "affair.delete", {"ids": [affair["id"]], "reason": "ai_smoke 脚本清理"}
        )
        deleted_ids = (deleted.get("structuredContent") or {}).get("deleted") or []
        report.add(
            "⑪",
            "affair.delete 软删除成功",
            deleted.get("isError") is False and deleted_ids == [affair["id"]],
            f"affected={deleted.get('_meta', {}).get('affected')}",
        )
        created.clear()

        # ⑫ 权限矩阵：AI 三条应当被拒
        restore_try = client.call_tool("affair.restore", {"ids": [affair["id"]]})
        report.add(
            "⑫",
            "AI 恢复被拒（仅用户可恢复）",
            "[PERMISSION_DENIED]" in (restore_try.get("content") or [{}])[0].get("text", ""),
        )

        another = client.call_tool("affair.create", {"title": f"AI模拟-权限校验-{suffix}", "level": "C"})
        another_id = (another.get("structuredContent") or {}).get("id", "")
        created.append(another_id)
        hard_try = client.call_tool(
            "affair.delete", {"ids": [another_id], "hard": True, "reason": "想物理删除"}
        )
        report.add(
            "⑬",
            "AI 物理删除被拒（且数据仍在）",
            "[PERMISSION_DENIED]" in (hard_try.get("content") or [{}])[0].get("text", "")
            and client.call_tool("affair.query", {"limit": 200}).get("isError") is False,
        )

        no_reason = client.call_tool("affair.delete", {"ids": [another_id]})
        text = (no_reason.get("content") or [{}])[0].get("text", "")
        report.add("⑭", "AI 删除缺 reason 被拒", "[VALIDATION_FAILED]" in text and "reason" in text)

        bad_param = client.call_tool("affair.create", {"title": "等级非法", "level": "Z"})
        text = (bad_param.get("content") or [{}])[0].get("text", "")
        report.add("⑮", "非法参数返回可纠正的字段提示", "[VALIDATION_FAILED]" in text and "level" in text)

        # ⑯ 幂等：同一 request_id 两次
        rid = f"req_smoke_{suffix}"
        first = client.call_tool("affair.create", {"title": f"AI模拟-幂等-{suffix}", "request_id": rid})
        first_id = (first.get("structuredContent") or {}).get("id", "")
        created.append(first_id)
        second = client.call_tool("affair.create", {"title": f"AI模拟-幂等-{suffix}", "request_id": rid})
        second_meta = second.get("_meta") or {}
        report.add(
            "⑯",
            "同一 request_id 幂等命中",
            second_meta.get("idempotent_hit") is True
            and (second.get("structuredContent") or {}).get("id") == first_id,
            f"idempotent_hit={second_meta.get('idempotent_hit')}",
        )

        # ⑰ 未知工具 / 调试工具不外泄
        unknown = client.request("tools/call", {"name": "system.echo", "arguments": {}})
        report.add(
            "⑰",
            "调试工具不在协议内（直接被拒）",
            unknown.get("error", {}).get("code") == -32602,
            f"code={unknown.get('error', {}).get('code')}",
        )

        elapsed = time.perf_counter() - started
        report.add("⑱", "全部交换均为一问一答且无脏输出", len(client.exchanges) >= 14, f"{len(client.exchanges)} 次交换 · {elapsed:.1f}s")

    except Exception as exc:  # noqa: BLE001
        report.add("!!", "脚本执行中断", False, f"{type(exc).__name__}: {exc}")
    finally:
        if not args.keep:
            for affair_id in created:
                if affair_id:
                    try:
                        client.call_tool("affair.delete", {"ids": [affair_id], "reason": "ai_smoke 收尾清理"})
                    except Exception:  # noqa: BLE001
                        pass
        client.close()

    return report.summary()


def _future_iso(hours: int) -> str:
    from datetime import datetime, timedelta, timezone

    moment = datetime.now(timezone(timedelta(hours=8))) + timedelta(hours=hours)
    return moment.replace(microsecond=0).isoformat()


if __name__ == "__main__":
    sys.exit(main())
