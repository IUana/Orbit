"""轻量任务账本（D41）。

tasks 表只放跨周期、有截止日或多步的事。待读论文、提醒、疑问不搬家，
由 task_view 视图统一成 (source, id, space, goal, deadline, status, ts)，用来算任务完成率。

TTL 加在任务上：expires_at 到了不删，只在晚间消息里问“继续 / 改期 / 关闭”，由用户决定。
情景记忆不加 TTL（按 TTL 删 episode 会伤到 LongMemEval 的时间推理题）。
"""
import json
from datetime import datetime

from .memory.scope import SPACES
from .memory.write_filter import describe_reason

KINDS = ("trip", "path", "goal")   # 行程、学习路径、目标。表上的 CHECK 只认这三种，加新的要重建表
OPEN = ("draft", "active")
STATUSES = ("draft", "active", "paused", "done", "closed")   # paused 只给 goal 用，不算进行中
KEEP_DAYS = 7          # “继续”默认再给 7 天


def _row(r) -> dict:
    d = dict(r)
    for k in ("constraints_json", "steps_json", "artifacts_json"):
        d[k.removesuffix("_json")] = json.loads(d.pop(k) or ("{}" if k == "constraints_json" else "[]"))
    return d


def create_task(store, clock, *, kind: str, goal: str, space: str, deadline: float | None = None,
                constraints: dict | None = None, steps: list | None = None, status: str = "draft",
                expires_at: float | None = None, task_id: str | None = None) -> dict:
    if kind not in KINDS:
        raise ValueError(f"不支持的任务类型 {kind}")
    if space not in SPACES or status not in STATUSES:
        raise ValueError("任务的空间或状态不合法")
    blocked = store.check_write(goal)
    if blocked:
        raise ValueError(f"任务目标被安全策略拦截（{blocked}：{describe_reason(blocked)}）")
    now = clock.time()
    if task_id is None:
        base = f"{kind}-{clock.now():%Y%m%d-%H%M%S}"
        task_id, n = base, 1
        while store.db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
            n += 1
            task_id = f"{base}-{n}"
    with store.db:
        store.db.execute(
            "INSERT INTO tasks(id, kind, space, goal, deadline, constraints_json, steps_json, status, artifacts_json,"
            " created_at, updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?)",
            (task_id, kind, space, goal, deadline, json.dumps(constraints or {}, ensure_ascii=False),
             json.dumps(steps or [], ensure_ascii=False), status, now, now, expires_at))
    return get_task(store, task_id)


def get_task(store, task_id: str) -> dict | None:
    r = store.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row(r) if r else None


def list_tasks(store, *, statuses=OPEN, space: str | None = None) -> list[dict]:
    sql = f"SELECT * FROM tasks WHERE status IN ({','.join('?' * len(statuses))})"
    args = list(statuses)
    if space:
        sql += " AND space = ?"
        args.append(space)
    return [_row(r) for r in store.db.execute(sql + " ORDER BY COALESCE(deadline, expires_at, created_at)", args)]


def set_status(store, clock, task_id: str, status: str) -> dict:
    task = get_task(store, task_id)
    if task is None:
        raise ValueError(f"找不到任务 {task_id}")
    if status not in STATUSES:
        raise ValueError(f"不合法的状态 {status}")
    with store.db:
        store.db.execute("UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?", (status, clock.time(), task_id))
    return get_task(store, task_id)


def snooze(store, clock, task_id: str, days: float = KEEP_DAYS) -> dict:
    """继续 / 改期：把 TTL 往后推 days 天（从现在算）。"""
    task = get_task(store, task_id)
    if task is None:
        raise ValueError(f"找不到任务 {task_id}")
    if task["status"] not in OPEN:
        raise ValueError(f"任务 {task_id} 已经是 {task['status']}，不需要续期")
    if not 0 < days <= 365:
        raise ValueError("天数要在 1–365 之间")
    with store.db:
        store.db.execute("UPDATE tasks SET expires_at = ?, updated_at = ? WHERE id = ?",
                         (clock.time() + days * 86400, clock.time(), task_id))
    return get_task(store, task_id)


def expired_tasks(store, clock, limit: int = 3) -> list[dict]:
    now = clock.time()
    return [t for t in list_tasks(store) if t["expires_at"] is not None and t["expires_at"] <= now][:limit]


def task_view_counts(store, space: str | None = None) -> dict[str, dict[str, int]]:
    sql, args = "SELECT source, status, COUNT(*) FROM task_view", []
    if space:
        sql += " WHERE space = ?"
        args.append(space)
    out: dict[str, dict[str, int]] = {}
    for source, status, n in store.db.execute(sql + " GROUP BY source, status", args):
        out.setdefault(source, {})[status] = n
    return out
