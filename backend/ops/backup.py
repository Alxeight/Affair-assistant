"""备份 / 导出 / 导入（FR-OPS-01）。

设计取舍：**备份包与导出包是同一种格式**。
规格 2.1.2 描述的背包本来就是一个 JSON 实体快照（含 checksum），而不是 .db 文件拷贝。
共用一套格式的好处是「导出即备份、恢复即导入」，演练路径与实际使用路径完全一致；
代价是包体积比裸 .db 大（JSON 无压缩），但本系统数据量级（万行以内）可接受。

为什么不用 `cp affairs.db`：
    1. WAL 模式下直接拷主文件会丢最近事务；
    2. 无法只导出业务实体（会把审计、幂等记录一起带走）；
    3. 换 schema 版本后无法做字段级兼容。

模块隔离：本模块**不 import 任何业务 ORM 模型**，只按表名做通用读写。
理由：ops 是横切层，不该因为 affairs 加了一列就要改备份代码；
表结构从 `PRAGMA table_info` 现取，字段增删自动跟随。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core import ids, timeutil

BACKUP_FORMAT = "affairs-butler-backup"
FORMAT_VERSION = 1

# 参与备份的实体（严格照规格 2.1.2）。
# 顺序 = 插入顺序：先父表后子表，避免 FK 约束失败；删除时反向。
ENTITY_TABLES: tuple[str, ...] = (
    "ai_models",
    "tags",
    "note_templates",
    "affairs",
    "notes",
    "rooms",
    "subtasks",
    "reminders",
    "affair_tags",
    "note_tags",
    "note_affair_links",
    "participants",
    "messages",
    "suggestions",
)

# 明确排除：运行时派生数据，不参与备份/恢复（规格 2.1.2）
EXCLUDED_TABLES: frozenset[str] = frozenset({
    "tool_audit_logs", "ai_usage_logs", "event_logs",
    "schema_migrations", "alembic_version", "backups",
    "idempotency_records", "demo_records",
})

# 需要重写外键的列（rename 策略用）
FK_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "subtasks": (("affair_id", "affairs"),),
    "reminders": (("affair_id", "affairs"),),
    "affair_tags": (("affair_id", "affairs"), ("tag_id", "tags")),
    "note_tags": (("note_id", "notes"), ("tag_id", "tags")),
    "note_affair_links": (("note_id", "notes"), ("affair_id", "affairs")),
    "participants": (("room_id", "rooms"),),
    "messages": (("room_id", "rooms"), ("reply_to", "messages")),
    "suggestions": (("message_id", "messages"),),
    "notes": (("source_room_id", "rooms"),),
}

# 副本标题后缀（rename 策略）
TITLE_COLUMNS: dict[str, str] = {
    "affairs": "title",
    "notes": "title",
    "rooms": "title",
    "note_templates": "name",
    "tags": "name",
    "ai_models": "name",
}


class BackupError(Exception):
    """备份/导入的业务异常；由工具层转成 ToolException。"""


@dataclass
class ImportPlan:
    strategy: str
    add: dict[str, int]
    overwrite: dict[str, int]
    skip: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "add": self.add,
            "overwrite": self.overwrite,
            "skip": self.skip,
            "total_add": sum(self.add.values()),
            "total_overwrite": sum(self.overwrite.values()),
            "total_skip": sum(self.skip.values()),
        }


def _jsonable(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return value


def canonical(payload: dict[str, Any]) -> str:
    """稳定序列化：键排序 + 不转义中文，保证同一份数据 checksum 稳定。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_checksum(payload: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


class BackupService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        clock: Any,
        settings: Any,
        bus: Any = None,
        backup_dir: Path | None = None,
    ) -> None:
        self.session = session
        self.clock = clock
        self.settings = settings
        self.bus = bus
        self.backup_dir = Path(backup_dir or getattr(settings, "backup_dir", "data/backups"))
        self.backup_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ 底层读写
    async def _columns(self, table: str) -> list[str]:
        rows = await self.session.execute(text(f'PRAGMA table_info("{table}")'))  # noqa: sql-string-format 表名来自白名单
        return [r[1] for r in rows.all()]

    async def _existing_tables(self) -> list[str]:
        rows = await self.session.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        )
        present = {r[0] for r in rows.all()}
        return [t for t in ENTITY_TABLES if t in present]

    async def dump(self) -> dict[str, Any]:
        """导出全部实体快照。软删除数据一并导出（规格要求）。"""
        entities: dict[str, list[dict[str, Any]]] = {}
        for table in await self._existing_tables():
            result = await self.session.execute(
                text(f'SELECT * FROM "{table}"')  # noqa: sql-string-format 同上
            )
            cols = list(result.keys())
            entities[table] = [
                {c: _jsonable(v) for c, v in zip(cols, row)} for row in result.all()
            ]
        return entities

    async def schema_version(self) -> str:
        try:
            row = await self.session.execute(text("SELECT version_num FROM alembic_version"))
            value = row.scalar_one_or_none()
            return str(value or "")
        except Exception:  # noqa: silent-except —— 未迁移的库没有该表，视为空版本
            return ""

    async def build_package(self) -> dict[str, Any]:
        entities = await self.dump()
        payload: dict[str, Any] = {
            "format": BACKUP_FORMAT,
            "format_version": FORMAT_VERSION,
            "schema_version": await self.schema_version(),
            "exported_at": timeutil.to_iso(self.clock.now_utc()),
            "app_version": getattr(self.settings, "app_version", ""),
            "counts": {k: len(v) for k, v in entities.items()},
            "entities": entities,
        }
        payload["checksum"] = compute_checksum(payload)
        return payload

    # ------------------------------------------------------------ 备份
    async def create(self, kind: str = "manual", *, note: str = "") -> dict[str, Any]:
        package = await self.build_package()
        backup_id = ids.new_id()
        ts = self.clock.now_utc().strftime("%Y%m%d_%H%M%S")
        suffix = f"_{note}" if note else ""
        # 文件名带 backup_id 尾 6 位：同一秒内连续备份不会互相覆盖（保留策略会误删）
        path = self.backup_dir / f"affairs_{ts}_{kind}{suffix}_{backup_id[-6:]}.json"
        body = json.dumps(package, ensure_ascii=False, indent=1)
        path.write_text(body, encoding="utf-8")

        await self.session.execute(
            text(
                "INSERT INTO backups (id, path, size_bytes, kind, schema_version, entity_counts, created_at) "
                "VALUES (:id, :path, :size, :kind, :schema, :counts, :created)"
            ),
            {
                "id": backup_id,
                "path": str(path.resolve()),
                "size": path.stat().st_size,
                "kind": kind,
                "schema": package["schema_version"],
                "counts": json.dumps(package["counts"], ensure_ascii=False),
                "created": timeutil.to_iso(self.clock.now_utc()),
            },
        )
        await self.session.commit()

        removed = await self._apply_retention()
        if self.bus is not None:
            self.bus.publish(
                "ops.backup.done",
                {"backup_id": backup_id, "path": str(path), "size": path.stat().st_size, "kind": kind},
            )
        return {
            "id": backup_id,
            "path": str(path.resolve()),
            "size_bytes": path.stat().st_size,
            "kind": kind,
            "schema_version": package["schema_version"],
            "counts": package["counts"],
            "created_at": timeutil.to_iso(self.clock.now_utc()),
            "pruned": removed,
        }

    async def _apply_retention(self) -> list[str]:
        """自动快照按天滚动保留 N 份；手动/迁移前/导入前快照不清。"""
        keep = int(getattr(self.settings, "backup_retention_count", 7))
        rows = await self.session.execute(
            text(
                "SELECT id, path FROM backups WHERE kind IN ('auto','daily') "
                "ORDER BY created_at DESC, id DESC"
            )
        )
        records = rows.all()
        pruned: list[str] = []
        for backup_id, path in records[keep:]:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
            await self.session.execute(
                text("DELETE FROM backups WHERE id = :id"), {"id": backup_id}
            )
            pruned.append(str(path))
        if pruned:
            await self.session.commit()
        return pruned

    async def list(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = await self.session.execute(
            text(
                "SELECT id, path, size_bytes, kind, schema_version, entity_counts, created_at "
                "FROM backups ORDER BY created_at DESC, id DESC LIMIT :limit"
            ),
            {"limit": int(limit)},
        )
        out = []
        for r in rows.all():
            exists = Path(r[1]).exists()
            out.append({
                "id": r[0],
                "path": r[1],
                "size_bytes": r[2],
                "kind": r[3],
                "schema_version": r[4],
                "counts": json.loads(r[5] or "{}"),
                "created_at": r[6],
                "file_exists": exists,
            })
        return out

    # ------------------------------------------------------------ 校验
    def verify(self, package: dict[str, Any]) -> None:
        """四道闸：格式 → 版本 → checksum → schema 兼容性。"""
        if not isinstance(package, dict):
            raise BackupError("备份包不是合法 JSON 对象")
        if package.get("format") != BACKUP_FORMAT:
            raise BackupError(f"不是本系统的备份包（format={package.get('format')!r}）")
        if int(package.get("format_version", 0)) != FORMAT_VERSION:
            raise BackupError(
                f"备份包格式版本 {package.get('format_version')} 与当前 {FORMAT_VERSION} 不兼容"
            )
        claimed = package.get("checksum")
        body = {k: v for k, v in package.items() if k != "checksum"}
        actual = compute_checksum(body)
        if claimed != actual:
            raise BackupError("备份包校验失败：内容与 checksum 不符（文件可能被修改或损坏）")

    async def verify_schema(self, package: dict[str, Any]) -> str:
        """返回提示语；不兼容时抛异常。"""
        incoming = str(package.get("schema_version") or "")
        current = await self.schema_version()
        if not incoming:
            return "备份包未记录 schema 版本，按当前版本处理"
        if incoming == current:
            return ""
        if _version_key(incoming) < _version_key(current):
            return f"备份包 schema {incoming} 旧于当前 {current}，将按字段名尽力对齐"
        raise BackupError(f"备份包 schema {incoming} 新于当前 {current}，请先升级应用")

    # ------------------------------------------------------------ 导入
    async def plan_import(self, package: dict[str, Any], strategy: str = "merge") -> ImportPlan:
        self.verify(package)
        entities = package.get("entities") or {}
        add: dict[str, int] = {}
        overwrite: dict[str, int] = {}
        skip: dict[str, int] = {}
        for table in ENTITY_TABLES:
            rows = entities.get(table) or []
            if not rows:
                add[table] = 0
                overwrite[table] = 0
                skip[table] = 0
                continue
            if strategy in ("overwrite", "rename"):
                add[table] = len(rows)
                overwrite[table] = 0
                skip[table] = 0
                continue
            existing = await self._existing_ids(table, [r.get("id") for r in rows])
            ov = sk = 0
            for row in rows:
                rid = row.get("id")
                if rid in existing:
                    if self._is_newer(row, existing[rid]):
                        ov += 1
                    else:
                        sk += 1
                else:
                    add[table] = add.get(table, 0) + 1
            add.setdefault(table, 0)
            overwrite[table] = ov
            skip[table] = sk
        return ImportPlan(strategy=strategy, add=add, overwrite=overwrite, skip=skip)

    async def _existing_ids(self, table: str, row_ids: Iterable[Any]) -> dict[str, str | None]:
        ids_list = [i for i in row_ids if i]
        if not ids_list:
            return {}
        cols = await self._columns(table)
        has_updated = "updated_at" in cols
        select_cols = "id, updated_at" if has_updated else "id"
        placeholders = ",".join(f":id{i}" for i in range(len(ids_list)))
        result = await self.session.execute(
            text(f'SELECT {select_cols} FROM "{table}" WHERE id IN ({placeholders})'),  # noqa: sql-string-format 表名白名单+参数化占位
            {f"id{i}": v for i, v in enumerate(ids_list)},
        )
        if has_updated:
            return {r[0]: r[1] for r in result.all()}
        return {r[0]: None for r in result.all()}

    @staticmethod
    def _is_newer(row: dict[str, Any], existing_updated: str | None) -> bool:
        incoming = str(row.get("updated_at") or "")
        if not incoming or not existing_updated:
            return False
        return incoming > str(existing_updated)

    async def import_package(
        self,
        package: dict[str, Any],
        strategy: str = "merge",
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if strategy not in ("merge", "overwrite", "rename"):
            raise BackupError(f"未知导入策略：{strategy}")
        plan = await self.plan_import(package, strategy)
        hint = await self.verify_schema(package)
        if dry_run:
            return {"dry_run": True, "plan": plan.to_dict(), "schema_hint": hint}

        entities = package.get("entities") or {}
        if strategy == "overwrite":
            pre = await self.create(kind="pre_import", note="auto")
        else:
            pre = await self.create(kind="pre_import", note="auto")

        try:
            if strategy == "overwrite":
                await self._wipe()
            id_map: dict[str, dict[str, str]] = {}
            payload: dict[str, list[dict[str, Any]]] = {}
            for table in ENTITY_TABLES:
                rows = [dict(r) for r in (entities.get(table) or [])]
                if strategy == "rename":
                    rows, mapping = self._rename_rows(table, rows, id_map)
                    id_map[table] = mapping
                payload[table] = rows
            for table in ENTITY_TABLES:
                await self._insert_rows(table, payload.get(table) or [], strategy)
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

        if self.bus is not None:
            self.bus.publish(
                "ops.import.done",
                {"strategy": strategy, "counts": plan.to_dict(), "pre_backup_id": pre["id"]},
            )
        return {
            "dry_run": False,
            "strategy": strategy,
            "plan": plan.to_dict(),
            "pre_backup_id": pre["id"],
            "pre_backup_path": pre["path"],
            "schema_hint": hint,
        }

    def _rename_rows(
        self, table: str, rows: list[dict[str, Any]], id_map: dict[str, dict[str, str]]
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        mapping: dict[str, str] = {}
        for row in rows:
            old = row.get("id")
            if old:
                mapping[old] = ids.new_id()
        for row in rows:
            old = row.get("id")
            if old:
                row["id"] = mapping[old]
            for col, ref_table in FK_COLUMNS.get(table, ()):
                val = row.get(col)
                if val and ref_table in id_map and val in id_map[ref_table]:
                    row[col] = id_map[ref_table][val]
            title_col = TITLE_COLUMNS.get(table)
            if title_col and isinstance(row.get(title_col), str):
                row[title_col] = f"{row[title_col]}（导入副本）"
        return rows, mapping

    async def _wipe(self) -> None:
        for table in reversed(ENTITY_TABLES):
            await self.session.execute(text(f'DELETE FROM "{table}"'))  # noqa: sql-string-format 表名白名单

    async def _insert_rows(self, table: str, rows: list[dict[str, Any]], strategy: str) -> None:
        if not rows:
            return
        cols = await self._columns(table)
        for row in rows:
            data = {k: v for k, v in row.items() if k in cols}
            if not data:
                continue
            if strategy == "merge" and row.get("id"):
                existing = await self._existing_ids(table, [row["id"]])
                if row["id"] in existing:
                    if not self._is_newer(row, existing[row["id"]]):
                        continue
                    set_clause = ", ".join(f'"{c}" = :{c}' for c in data if c != "id")
                    if set_clause:
                        await self.session.execute(
                            text(f'UPDATE "{table}" SET {set_clause} WHERE id = :id'),  # noqa: sql-string-format 同上
                            data,
                        )
                    continue
            col_sql = ", ".join(f'"{c}"' for c in data)
            val_sql = ", ".join(f":{c}" for c in data)
            await self.session.execute(
                text(f'INSERT INTO "{table}" ({col_sql}) VALUES ({val_sql})'),  # noqa: sql-string-format 同上
                data,
            )


def _version_key(version: str) -> tuple[int, int]:
    """把 `20261107_01` 转成可比较的元组；非法格式排最前，避免误判为更新。"""
    try:
        head, _, seq = version.partition("_")
        return int(head), int(seq or 0)
    except ValueError:
        return 0, 0


def load_package(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise BackupError(f"备份文件不存在：{path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BackupError(f"备份文件不是合法 JSON：{exc}") from exc


def now_stamp(clock: Any) -> str:
    return datetime.fromtimestamp(clock.now_utc().timestamp()).isoformat()
