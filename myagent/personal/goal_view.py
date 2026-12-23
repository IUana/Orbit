"""桌面端“目标”页的数据（D73 ⑰）：只读 memory.db 和研究卡片，按固定字段拼好给前端。

和任务页一样：进度、成本都现算，不写库；按钮（暂停 / 恢复 / 关闭 / 改档位 / 跑一轮）由网关转给同一个 Action，
等同用户自己敲斜杠命令。论文标题、依据这些外部文字前端一律用 textContent 显示（不变量 7 的展示端）。
"""
import json

from . import learning, research
from .goals import ALERTS, FOCUS, LEVELS, TEMPLATES, effective_level, get_goal, live_goals
from .memory import decisions as dec
from .tasks import list_tasks

ALERT_KIND = research.ALERT_LABEL
STATUS = {"active": "进行中", "paused": "已暂停", "done": "已完成", "closed": "已关闭"}
DECISION_STATUS = {"active": "生效中", "review": "待重新评估", "superseded": "已被取代", "retracted": "已撤回"}
WEEK = 7 * 86400


def _base(store, clock, g: dict, permission: str) -> dict:
    c = g["constraints"]
    level = c.get("autonomy", "auto")
    eff = effective_level(level, "auto", permission)
    return {"id": g["id"], "title": g["goal"], "template": c.get("template"),
            "template_label": TEMPLATES.get(c.get("template"), "?"), "status": g["status"],
            "status_label": STATUS.get(g["status"], g["status"]), "level": level, "level_label": LEVELS.get(level, "?"),
            "effective_label": LEVELS[eff] if eff != level else "", "deadline": g.get("deadline"),
            "created_at": g["created_at"]}


def _research_summary(store, clock, g: dict) -> dict:
    gid = g["id"]
    pending = store.db.execute("SELECT COUNT(*) FROM goal_alerts WHERE goal_id = ? AND status = 'pending'", (gid,)).fetchone()[0]
    last = store.db.execute("SELECT * FROM goal_runs WHERE goal_id = ? ORDER BY started_at DESC LIMIT 1", (gid,)).fetchone()
    rows = store.db.execute("SELECT COUNT(*) FROM goal_papers WHERE goal_id = ? AND stage = 'judged'"
                            " AND relation IN ('overlap','method','progress')", (gid,)).fetchone()[0]
    return {"pending_alerts": pending, "papers": rows, "last_run": last["started_at"] if last else None}


def _learning_summary(store, clock, g: dict) -> dict:
    st = learning.status(store, clock, g)
    return {"done": st["done"], "total": st["total"], "days_left": st["days_left"], "behind": st["behind"],
            "path_ok": st["path_ok"], "passed": st["passed"], "overdue": st["overdue"], "overloaded": st["overloaded"]}


def overview(store, clock, permission: str = "standard") -> dict:
    """进行中 / 暂停的目标，加最近 30 天完成或关闭的（方便回看）。"""
    goals = live_goals(store)
    recent = [t for t in list_tasks(store, statuses=("done", "closed"))
              if t["kind"] == "goal" and clock.time() - t["updated_at"] <= 30 * 86400]
    out = []
    for g in goals + recent:
        item = _base(store, clock, g, permission)
        item.update(_research_summary(store, clock, g) if item["template"] == "research" else _learning_summary(store, clock, g))
        out.append(item)
    return {"goals": out, "limits": {"research": 3, "learning": 5}}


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
    c = g["constraints"]
    out = _base(store, clock, g, permission)
    out["decisions"] = _decisions(store, g)
    runs, week = _runs(store, g["id"], clock.time())
    out["runs"], out["week"] = runs, week
    if out["template"] == "research":
        card = research.read_card(vault, g) if vault else {}
        card_rel, table_rel = research.card_paths(g)
        owner = store.db.execute("SELECT owner FROM notes WHERE path = ?", (card_rel,)).fetchone()
        out.update(
            keywords=c.get("keywords") or [], focus=FOCUS.get(c.get("focus"), ""),
            alert_on=[ALERTS[a] for a in c.get("alert_on") or [] if a in ALERTS],
            card={"path": card_rel if vault and (vault / card_rel).is_file() else None, "table": table_rel,
                  "owner": owner["owner"] if owner else None,
                  "sections": [{"label": label, "text": card.get(key, "")} for key, label in research.CARD_SECTIONS]},
            papers=[{"title": r["title"], "source": r["source"], "relation": research.RELATIONS.get(r["relation"], ""),
                     "relation_key": r["relation"], "evidence": r["evidence"] or "", "note": r["note"] or "",
                     "seen_at": r["seen_at"], "written": bool(r["written"]),
                     "premises": json.loads(r["premises_json"] or "[]")}
                    for r in store.db.execute(
                        "SELECT * FROM goal_papers WHERE goal_id = ? AND stage = 'judged'"
                        " AND relation IN ('overlap','method','progress') ORDER BY seen_at DESC, coarse DESC LIMIT 40",
                        (g["id"],))],
            alerts=[{"id": a["id"], "kind": ALERT_KIND.get(a["kind"], a["kind"]), "text": a["text"],
                     "status": a["status"], "created_at": a["created_at"]}
                    for a in store.db.execute("SELECT * FROM goal_alerts WHERE goal_id = ? ORDER BY created_at DESC LIMIT 10",
                                              (g["id"],))],
            skipped=store.db.execute("SELECT COUNT(*) FROM goal_papers WHERE goal_id = ? AND stage = 'skipped'",
                                     (g["id"],)).fetchone()[0])
    else:
        st = learning.status(store, clock, g)
        today = {s["id"] for s in st["today"]}
        out.update(
            path_id=c.get("path_id"), acceptance=c.get("acceptance"),
            progress={k: st[k] for k in ("done", "total", "days_left", "quota", "cap", "behind", "path_ok", "passed",
                                         "overdue", "overloaded")},
            steps=[{"title": s["title"], "ok": bool(s["ok"]), "today": s["id"] in today, "seen": s["last_review"] is not None, "level": int(s["level"] or 0),
                    "retention": round(float(s["R"]), 3), "blocking": bool(s["blocking"])} for s in st["states"]],
            skipped_steps=len(c.get("skipped") or []))
    return out
