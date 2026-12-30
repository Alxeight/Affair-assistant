"""事件名常量（唯一真源）。

禁止在业务代码里写裸字符串事件名 —— 拼写漂移是最难查的一类 bug。
M0 只用到 SELFCHECK_* 与 AI_TOOL_CALLED；其余为 M1 起的业务事件，先占位锁定命名。
"""

# ---- 事务 ----
AFFAIR_CREATED = "affair.created"
AFFAIR_UPDATED = "affair.updated"
AFFAIR_ARCHIVED = "affair.archived"
AFFAIR_ARCHIVED_BULK = "affair.archived.bulk"
AFFAIR_RESTORED = "affair.restored"
AFFAIR_DELETED = "affair.deleted"
AFFAIR_PINNED = "affair.pinned"
SUBTASK_UPDATED = "affair.subtask.updated"

# ---- 笔记 ----
NOTE_CREATED = "note.created"
NOTE_UPDATED = "note.updated"
NOTE_DELETED = "note.deleted"
NOTE_LINKED = "note.linked"

# ---- 会议室 ----
ROOM_CREATED = "room.created"
ROOM_MESSAGE = "room.message.created"
ROOM_SUMMARY = "room.summary.created"

# ---- AI ----
AI_TOOL_CALLED = "ai.tool_called"
AI_USAGE = "ai.usage"

# ---- 运维 ----
OPS_BACKUP_DONE = "ops.backup.done"
OPS_IMPORT_DONE = "ops.import.done"
REMINDER_DUE = "reminder.due"

# ---- M0 自检事件（M1 起由业务事件取代，保留用于内核回归） ----
SELFCHECK_RECORD_CREATED = "selfcheck.record.created"
SELFCHECK_RECORD_DELETED = "selfcheck.record.deleted"
SELFCHECK_RECORD_RESTORED = "selfcheck.record.restored"

ALL_EVENTS: tuple[str, ...] = (
    AFFAIR_CREATED, AFFAIR_UPDATED, AFFAIR_ARCHIVED, AFFAIR_ARCHIVED_BULK, AFFAIR_RESTORED,
    AFFAIR_DELETED, AFFAIR_PINNED, SUBTASK_UPDATED,
    NOTE_CREATED, NOTE_UPDATED, NOTE_DELETED, NOTE_LINKED,
    ROOM_CREATED, ROOM_MESSAGE, ROOM_SUMMARY,
    AI_TOOL_CALLED, AI_USAGE,
    OPS_BACKUP_DONE, OPS_IMPORT_DONE, REMINDER_DUE,
    SELFCHECK_RECORD_CREATED, SELFCHECK_RECORD_DELETED, SELFCHECK_RECORD_RESTORED,
)
