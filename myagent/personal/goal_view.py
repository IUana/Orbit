"""桌面端“目标”页的数据（D73 ⑰）：只读 memory.db 和研究卡片，按固定字段拼好给前端。

和任务页一样：进度、成本都现算，不写库；按钮（暂停 / 恢复 / 关闭 / 改档位 / 跑一轮）由网关转给同一个 Action，
等同用户自己敲斜杠命令。论文标题、依据这些外部文字前端一律用 textContent 显示（不变量 7 的展示端）。
"""
from .goals import LEVELS, TEMPLATES, effective_level, get_goal, label_of, limits_text, live_goals
from .memory import decisions as dec
from .tasks import list_tasks

STATUS = {"active": "进行中", "paused": "已暂停", "done": "已完成", "closed": "已关闭"}
DECISION_STATUS = {"active": "生效中", "review": "待重新评估", "superseded": "已被取代", "retracted": "已撤回"}
WEEK = 7 * 86400


def _base(store, clock, g: dict, permission: str) -> dict:
    c = g["constraints"]
    level = c.get("autonomy", "auto")
    eff = effective_level(level, "auto", permission)
    return {"id": g["id"], "title": g["goal"], "template": c.get("template"),
            "template_label": label_of(c.get("template")), "status": g["status"],
            "status_label": STATUS.get(g["status"], g["status"]), "level": level, "level_label": LEVELS.get(level, "?"),
            "effective_label": LEVELS[eff] if eff != level else "", "deadline": g.get("deadline"),
            "created_at": g["created_at"]}


def overview(store, clock, permission: str = "standard") -> dict:
    """进行中 / 暂停的目标，加最近 30 天完成或关闭的（方便回看）。"""
    goals = live_goals(store)
    recent = [t for t in list_tasks(store, statuses=("done", "closed"))
              if t["kind"] == "goal" and clock.time() - t["updated_at"] <= 30 * 86400]
    out = []
    for g in goals + recent:
        t = TEMPLATES.get(g["constraints"].get("template"))
        out.append({**_base(store, clock, g, permission), **(t.summary(store, clock, g) if t else {})})
    return {"goals": out, "limits": limits_text()}


def _decisions(store, g: dict) -> list[dict]:
    rows = [d for d in dec.list_decisions(store, spaces=[g["space"]], statuses=dec.STATUSES)
            if d.get("goal_id") in (None, "", g["id"])]
    rows.sort(key=lambda d: d["created_at"])
    return [{"id": d["id"], "conclusion": d["conclusion"], "status": d["status"],
             "status_label": DECISION_STATUS.get(d["status"], d["status"]), "created_at": d["created_at"],
             "review_at": d.get("review_at"), "superseded_by": d.get("superseded_by"),
             "linked": d.get("goal_id") == g["id"],
             "reasons": [r["text"] for r in d["reasons"]], "premises": [p["text"] for p in d["premises"]]} for d in rows]


def _runs(store, gid: str, now: float) -> tuple[list[dict], dict]:
    rows = [dict(r) for r in store.db.execute("SELECT * FROM goal_runs WHERE goal_id = ? ORDER BY started_at DESC LIMIT 8", (gid,))]
    runs = [{"started_at": r["started_at"], "trigger": r["trigger"], "status": r["status"], "judged": r["judged"],
             "skipped": r["skipped"], "alerts": r["alerts"], "tokens": r["tokens"], "error": r["error"]} for r in rows]
    week = store.db.execute("SELECT COUNT(*), COALESCE(SUM(tokens), 0), COALESCE(SUM(judged), 0) FROM goal_runs"
                            " WHERE goal_id = ? AND started_at >= ?", (gid, now - WEEK)).fetchone()
    return runs, {"runs": week[0], "tokens": week[1], "judged": week[2]}


def detail(store, clock, goal_id: str, *, vault=None, permission: str = "standard") -> dict:
    g = get_goal(store, goal_id)
    out = _base(store, clock, g, permission)
    out["decisions"] = _decisions(store, g)
    out["runs"], out["week"] = _runs(store, g["id"], clock.time())
    t = TEMPLATES.get(out["template"])
    return {**out, **(t.detail(store, clock, g, vault) if t else {})}
