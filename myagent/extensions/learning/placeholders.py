"""占位知识点（D77 ③④）：学习路径里、库里还没有笔记的步骤。

就是 `spots` 里 `path` 为空的一行，不写文件：测验、掌握度、误解都按 spot id 记，所以马上能学能测；
`/沉淀` 同名概念时笔记写到同一个 id 上，作答记录接着算。
没练过的占位只是“计划要学”，不能当成“学过、到期了”。各处要不要算它：
- 复习、顺带建议：练过才算（PRACTISED）；- 知识库页、论文推荐、手写笔记证据：有笔记才算（HAS_NOTE）。
"""
import uuid

from ...personal.review_filter import is_reviewable_concept
from ...personal.tasks import list_tasks

HAS_NOTE = "path IS NOT NULL"
PRACTISED = "(path IS NOT NULL OR last_review IS NOT NULL)"
NAME_MAX = 40


def is_placeholder(spot: dict) -> bool:
    return spot["path"] is None


def clean_name(store, name: str) -> str | None:
    """步骤名：去空白；太长（多半是整句话）、不可复习、过不了写入过滤的返回 None。"""
    s = " ".join(str(name or "").split()).strip(" 。.;；")
    if not s or len(s) > NAME_MAX or not is_reviewable_concept(s) or store.check_write(s):
        return None
    return s


def ensure(store, clock, title: str) -> str:
    """同名的已有就用已有的（预览之后可能刚沉淀过），没有才建占位。返回 spot id。"""
    row = store.db.execute("SELECT id FROM spots WHERE lower(title) = lower(?) ORDER BY path IS NULL", (title,)).fetchone()
    if row:
        return row["id"]
    sid, now = f"spot-{uuid.uuid4().hex[:8]}", clock.time()
    with store.db:
        store.db.execute("INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, last_seen, lapses,"
                         " importance, created_at) VALUES (?, ?, NULL, 0, 1.0, NULL, NULL, ?, 0, 1.0, ?)", (sid, title, now, now))
    return sid


def prune(store) -> int:
    """夜间清理：不在任何没结束的路径里、也从没留下过作答 / 误解 / 疑问的占位行。练过的一律保留。"""
    keep = {sid for t in list_tasks(store, statuses=("draft", "active", "paused")) if t["kind"] == "path" for sid in t["steps"]}
    gone = [r["id"] for r in store.db.execute(
        "SELECT id FROM spots s WHERE path IS NULL AND last_review IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM mastery_events e WHERE e.spot_id = s.id AND e.kind != 'exposure')"
        " AND NOT EXISTS (SELECT 1 FROM misconceptions m WHERE m.spot_id = s.id)"
        " AND NOT EXISTS (SELECT 1 FROM questions q WHERE q.spot_id = s.id)") if r["id"] not in keep]
    with store.db:
        for sid in gone:
            store.db.execute("DELETE FROM spots WHERE id = ?", (sid,))
            store.db.execute("DELETE FROM prereqs WHERE (src_id = ? OR dst_id = ?) AND source = 'model_inferred'", (sid, sid))
            store.db.execute("DELETE FROM mastery_events WHERE spot_id = ?", (sid,))
    return len(gone)
