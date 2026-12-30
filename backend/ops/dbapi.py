"""运维台的数据库浏览器与智能体视图（v1.0）。

两个刻意的设计选择
------------------
1) **只读，且表名走白名单校验**。表名来自 sqlite_master 查询结果，拼接前
   先用 `SELECT 1 FROM sqlite_master WHERE name=?` 确认它真的存在，因此
   `'; DROP TABLE'` 这类输入连第一条查询都过不去。
2) **敏感列在出口脱敏**。三处：用户访问码摘要、加密后的 AI Key、运维密码摘要。
   运维台要"看到数据情况"，但没有任何运维动作需要读取这三个值。

智能体视图解决的原始问题
------------------------
"我给出去的注册码，那些 agent 到底在干什么" —— 旧运维台只能看到工具调用流水，
分不清是人还是机器调的。现在按 kind='ai' 的 users 聚合：调了多少次、常用哪些
工具、花了多少 token、最后一次是什么时候。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

# 出口脱敏：列名命中就替换。宁可打码，也不要在页面上留一份可复制的密钥。
SENSITIVE_COLUMNS: dict[str, str] = {
    "token_hash": "••• 已脱敏 •••",
    "ai_key_cipher": "••• 已脱敏 •••",
    "ops_password_hash": "••• 已脱敏 •••",
}

MAX_ROWS = 200


class DbError(Exception):
    def __init__(self, message: str, *, code: str = "DB_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


async def list_tables(session) -> list[dict[str, Any]]:
    """全部表 + 行数。包含 FTS 虚表与 alembic_version（运维需要看到它们）。"""
    rows = (
        await session.execute(
            text(
                "SELECT name, type FROM sqlite_master "
                "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            )
        )
    ).all()
    out: list[dict[str, Any]] = []
    for name, kind in rows:
        try:
            count = (await session.execute(text(f'SELECT COUNT(*) FROM "{name}"'))).scalar()
        except Exception:  # noqa: BLE001 - 虚表偶尔不可计数，不该让整页挂掉
            count = -1
        out.append({"name": name, "type": kind, "rows": int(count or 0)})
    return out


async def table_columns(session, name: str) -> list[dict[str, Any]]:
    rows = (await session.execute(text(f'PRAGMA table_info("{name}")'))).all()
    # PRAGMA 返回 (cid, name, type, notnull, dflt_value, pk)
    return [
        {"name": r[1], "type": r[2] or "", "notnull": bool(r[3]), "pk": bool(r[5])}
        for r in rows
    ]


async def _assert_table(session, name: str) -> None:
    if not name or len(name) > 64:
        raise DbError("表名不合法", code="BAD_TABLE")
    found = (
        await session.execute(
            text(
                "SELECT 1 FROM sqlite_master "
                "WHERE type IN ('table','view') AND name = :n"
            ),
            {"n": name},
        )
    ).first()
    if not found:
        raise DbError(f"表不存在：{name}", code="NO_TABLE")


def _mask(row: dict[str, Any]) -> dict[str, Any]:
    for col, replacement in SENSITIVE_COLUMNS.items():
        if col in row and row[col]:
            row[col] = replacement
    return row


async def read_table(
    session,
    name: str,
    *,
    limit: int = 50,
    offset: int = 0,
    keyword: str = "",
    order_by: str = "",
    order: str = "desc",
) -> dict[str, Any]:
    """分页读一张表。keyword 会 CAST 到文本后全列 LIKE，够运维用。"""
    await _assert_table(session, name)
    cols = await table_columns(session, name)
    col_names = [c["name"] for c in cols]
    limit = max(1, min(int(limit), MAX_ROWS))
    offset = max(0, int(offset))

    where = ""
    params: dict[str, Any] = {}
    kw = (keyword or "").strip()
    if kw and col_names:
        like = f"%{kw}%"
        clauses = []
        for i, col in enumerate(col_names):
            key = f"k{i}"
            clauses.append(f'CAST("{col}" AS TEXT) LIKE :{key}')
            params[key] = like
        where = " WHERE (" + " OR ".join(clauses) + ")"

    order_sql = ""
    if order_by and order_by in col_names:
        direction = "DESC" if str(order).lower() != "asc" else "ASC"
        order_sql = f' ORDER BY "{order_by}" {direction}'

    total = (
        await session.execute(text(f'SELECT COUNT(*) FROM "{name}"{where}'), params)
    ).scalar()

    sql = f'SELECT * FROM "{name}"{where}{order_sql} LIMIT :_lim OFFSET :_off'
    params.update({"_lim": limit, "_off": offset})
    rows = (await session.execute(text(sql), params)).mappings().all()

    return {
        "table": name,
        "columns": cols,
        "items": [_mask(dict(r)) for r in rows],
        "total": int(total or 0),
        "limit": limit,
        "offset": offset,
    }


async def agents_overview(session, *, days: int = 30) -> dict[str, Any]:
    """按 agent 账号聚合使用情况。这是运维台的核心一屏。"""
    windows = f"-{int(max(1, min(days, 365)))} days"

    agents = (
        await session.execute(
            text(
                "SELECT id, username, role, disabled, note, created_at, "
                "last_seen_at, ai_key_mode "
                "FROM users WHERE kind = 'ai' ORDER BY created_at DESC"
            )
        )
    ).mappings().all()

    # 一次把所有 agent 的调用聚合出来，避免 N+1（agent 多起来页面会卡）
    call_rows = (
        await session.execute(
            text(
                "SELECT user_id, tool, result_code, created_at, elapsed_ms "
                "FROM tool_audit_logs WHERE user_id != '' "
                f"AND created_at >= datetime('now', '{windows}')"
            )
        )
    ).mappings().all()

    usage_rows = (
        await session.execute(
            text(
                "SELECT owner_id, SUM(tokens_in) AS tin, SUM(tokens_out) AS tout, "
                "SUM(cost) AS cost, COUNT(*) AS calls "
                "FROM ai_usage_logs WHERE owner_id != '' "
                f"AND created_at >= datetime('now', '{windows}') GROUP BY owner_id"
            )
        )
    ).mappings().all()
    usage_map = {r["owner_id"]: r for r in usage_rows}

    room_rows = (
        await session.execute(
            text("SELECT owner_id, COUNT(*) AS n FROM rooms WHERE owner_id != '' GROUP BY owner_id")
        )
    ).mappings().all()
    room_map = {r["owner_id"]: int(r["n"] or 0) for r in room_rows}

    by_user: dict[str, dict[str, Any]] = {}
    for r in call_rows:
        uid = r["user_id"]
        bucket = by_user.setdefault(
            uid,
            {"calls": 0, "failed": 0, "tools": {}, "last_at": "", "elapsed_sum": 0},
        )
        bucket["calls"] += 1
        if r["result_code"] not in ("OK", "ok", ""):
            bucket["failed"] += 1
        bucket["tools"][r["tool"]] = bucket["tools"].get(r["tool"], 0) + 1
        bucket["elapsed_sum"] += int(r["elapsed_ms"] or 0)
        if r["created_at"] > bucket["last_at"]:
            bucket["last_at"] = r["created_at"]

    items: list[dict[str, Any]] = []
    for a in agents:
        stat = by_user.get(a["id"], {})
        tools = sorted(
            (stat.get("tools") or {}).items(), key=lambda kv: kv[1], reverse=True
        )[:6]
        usage = usage_map.get(a["id"])
        calls = int(stat.get("calls") or 0)
        items.append(
            {
                "id": a["id"],
                "username": a["username"],
                "role": a["role"],
                "disabled": bool(a["disabled"]),
                "note": a["note"] or "",
                "created_at": a["created_at"],
                "last_seen_at": a["last_seen_at"],
                "calls": calls,
                "failed": int(stat.get("failed") or 0),
                "avg_ms": round(stat["elapsed_sum"] / calls) if calls else 0,
                "last_call_at": stat.get("last_at") or "",
                "top_tools": [{"tool": t, "count": c} for t, c in tools],
                "tokens_in": int(usage["tin"] or 0) if usage else 0,
                "tokens_out": int(usage["tout"] or 0) if usage else 0,
                "cost": round(float(usage["cost"] or 0), 4) if usage else 0.0,
                "rooms": room_map.get(a["id"], 0),
            }
        )

    totals = {
        "agents": len(items),
        "active": sum(1 for i in items if i["calls"] > 0),
        "calls": sum(i["calls"] for i in items),
        "failed": sum(i["failed"] for i in items),
        "tokens": sum(i["tokens_in"] + i["tokens_out"] for i in items),
        "cost": round(sum(i["cost"] for i in items), 4),
    }
    return {"items": items, "totals": totals, "days": days}


async def recent_agent_calls(session, *, username: str = "", limit: int = 60) -> dict[str, Any]:
    """某个 agent 最近调了什么（带脱敏后的参数摘要）。"""
    limit = max(1, min(int(limit), 200))
    params: dict[str, Any] = {"_lim": limit}
    sql = (
        "SELECT l.id, l.user_id, l.tool, l.result_code, l.params_preview, "
        "l.elapsed_ms, l.created_at, u.username "
        "FROM tool_audit_logs l LEFT JOIN users u ON u.id = l.user_id "
        "WHERE l.user_id != ''"
    )
    if username:
        sql += " AND u.username = :uname"
        params["uname"] = username
    sql += " ORDER BY l.created_at DESC LIMIT :_lim"
    rows = (await session.execute(text(sql), params)).mappings().all()
    return {"items": [dict(r) for r in rows], "count": len(rows)}


async def db_overview(session, *, db_bytes: int = 0) -> dict[str, Any]:
    """顶部概览：库大小、用户数、各主要表规模。"""
    async def count(sql: str) -> int:
        try:
            return int((await session.execute(text(sql))).scalar() or 0)
        except Exception:  # noqa: BLE001
            return 0

    return {
        "db_bytes": int(db_bytes or 0),
        "users_total": await count("SELECT COUNT(*) FROM users"),
        "users_human": await count("SELECT COUNT(*) FROM users WHERE kind='human'"),
        "users_ai": await count("SELECT COUNT(*) FROM users WHERE kind='ai'"),
        "invites_unused": await count(
            "SELECT COUNT(*) FROM invite_codes WHERE used_by IS NULL"
        ),
        "affairs_total": await count("SELECT COUNT(*) FROM affairs"),
        "affairs_live": await count(
            "SELECT COUNT(*) FROM affairs WHERE status != 'deleted'"
        ),
        "notes_total": await count("SELECT COUNT(*) FROM notes"),
        "rooms_total": await count("SELECT COUNT(*) FROM rooms"),
        "messages_total": await count("SELECT COUNT(*) FROM messages"),
        "audit_total": await count("SELECT COUNT(*) FROM tool_audit_logs"),
        "ai_calls_total": await count("SELECT COUNT(*) FROM ai_usage_logs"),
    }
