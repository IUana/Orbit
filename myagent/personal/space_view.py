"""桌面端顶栏和空白对话页的“空间摘要”（D78）：同一个位置，学习空间说学习的事，生活空间说生活的事。

只读、不调模型、不联网；最多三条，没有就给空列表，由前端写引导语。每条带 page / tab，点了跳到对应页面。
只显示给用户自己看，不进会话日志，也不进模型上下文。
"""
import json

from . import learning
from .goals import live_goals
from .memory.scope import LABEL
from .tasks import list_tasks
from .vault.placeholders import PRACTISED

MAX_ITEMS = 3


def _study(store, clock, modules) -> list[dict]:
    out = []
    if modules is None or "learning" in modules:
        for g in live_goals(store, "learning"):
            if g["status"] == "paused":
                continue
            st = learning.status(store, clock, g)
            left = st["total"] - st["done"]
            if st["overdue"]:
                text = f"「{g['goal']}」过了截止日，还差 {left} 步"
            elif left:
                text = f"「{g['goal']}」还差 {left} 步，剩 {st['days_left']} 天"
            else:
                text = f"「{g['goal']}」每一步都达标了，差一道验收题"
            out.append({"icon": "target", "text": text, "page": "goals"})
        due = store.db.execute(f"SELECT COUNT(*) FROM spots WHERE {PRACTISED} AND due IS NOT NULL AND due <= ?",
                               (clock.time(),)).fetchone()[0]
        if due:
            out.append({"icon": "book", "text": f"{due} 个知识点该复习了", "page": "profile", "tab": "study"})
    if modules is None or "papers" in modules:
        reading = len(store.list_reading_queue("queued", 200))
        if reading:
            out.append({"icon": "tag", "text": f"待读论文 {reading} 篇", "page": "chat", "draft": "/papers"})
    return out


def _life(store, clock, modules, jobs) -> list[dict]:
    out = []
    now = clock.time()
    rows = sorted((j for j in jobs if not j.builtin and j.enabled and j.next_run and j.next_run >= now), key=lambda j: j.next_run)
    if rows:
        out.append({"icon": "bell", "ts": rows[0].next_run, "text": rows[0].name, "page": "tasks"})
    if modules is None or "travel" in modules:
        trips = sorted((t for t in list_tasks(store) if t["kind"] == "trip" and (t.get("deadline") or 0) >= now),
                       key=lambda t: t["deadline"])
        if trips:
            out.append({"icon": "travel", "ts": trips[0]["deadline"], "text": trips[0]["goal"], "page": "tasks"})
    if modules is None or "ledger" in modules:
        from .life.ledger import month_summary
        d = clock.now()
        s = month_summary(store, d.strftime("%Y-%m"), d.tzinfo)
        if s["count"]:
            spent = "、".join(f"{v:g} {'元' if c == 'CNY' else c}" for c, v in s["totals"].items())
            total = next((b for b in s["budgets"] if b["category"] == "总"), None)
            text = f"{d.month} 月花了 {spent}" + (f"，预算 {total['cap']:g} 元" if total else "")
            out.append({"icon": "life", "text": text, "page": "profile", "tab": "life"})
    return out


def home(store, clock, space: str, *, modules=None, jobs=()) -> dict:
    items = _life(store, clock, modules, jobs) if space == "life" else _study(store, clock, modules)
    return {"space": space, "space_label": LABEL[space], "items": items[:MAX_ITEMS]}
