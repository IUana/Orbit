"""“我的画像”页里学习那部分（D76，只读）：各组知识点的状态、先练什么、单个知识点的详情。

掌握度、保持率、误解都用现成的判定（prereqs.spot_state），这里只多给一个展示用的状态。
“先练什么”取早报候选里第一件学习类的事，两处不会给出不同的建议。
"""
from ...personal.goals import live_goals
from ...personal.profile_view import gist
from . import answers, goal, teaching
from . import misconceptions as mis
from .mastery import PROBE, TARGET_R
from .paths import active_paths, path_states, step_focus
from .placeholders import PRACTISED
from .prereqs import requires_of, spot_state

LEARN_KINDS = ("goal_accept", "goal_step", "review_spot", "path_step")
MAX_OTHER_SPOTS = 60


def page(store, clock, plan) -> dict:
    """plan：今日计划的全部候选，和早报用同一份。visibility 是“谁能看到”里属于学习的那一行。"""
    spots = store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0]
    return {"study": _study(store, clock, plan),
            "visibility": [{"name": "知识点和误解", "count": spots, "how": {"study": "main", "life": "none"}}]}


def _misconception(m: dict, now: float) -> dict:
    return {"id": m["id"], "text": m["text"], "short": gist(m["text"])["text"], "quote": m["quote"], "status": m["status"],
            "created_at": m["created_at"], "ready": mis.ready_to_verify(m, now)}


def spot_item(store, clock, sp: dict) -> dict:
    """sp 是 prereqs.spot_state 的结果。没有复习记录时 retention 给 None：不能把“没学过”画成“记得 0%”。"""
    rows = [_misconception(m, clock.time()) for m in mis.list_for_spot(store, sp["id"])]
    seen = sp["last_review"] is not None
    level = int(sp["level"] or 0)
    if any(m["status"] == "active" for m in rows):
        state = "wrong"
    elif any(m["status"] == "repairing" for m in rows):
        state = "verify"
    elif not seen:
        state = "new"
    elif sp["R"] <= TARGET_R:
        state = "due"
    else:
        state = "ok" if sp["ok"] else "learning"
    return {"id": sp["id"], "title": sp["title"], "level": level, "retention": round(float(sp["R"]), 3) if seen else None,
            "half_life_days": sp["half_life_days"], "last_review": sp["last_review"], "due": sp["due"],
            "ok": bool(sp["ok"]), "note": bool(sp["path"]), "focus": step_focus(store, sp["id"]), "state": state, "misconceptions": rows}


def _study(store, clock, plan) -> dict:
    groups, used, covered = [], set(), set()
    for g in live_goals(store, "learning"):
        st = goal.status(store, clock, g)
        if st["path"]:
            covered.add(st["path"]["id"])
        used.update(s["id"] for s in st["states"])
        groups.append({"id": g["id"], "kind": "goal", "title": g["goal"], "paused": g["status"] == "paused",
                       "deadline": g.get("deadline"), "acceptance": g["constraints"].get("acceptance"),
                       **{k: st[k] for k in ("done", "total", "days_left", "quota", "cap", "behind", "overdue", "path_ok")},
                       "spots": [spot_item(store, clock, s) for s in st["states"]]})
    for t in active_paths(store):
        if t["id"] in covered:
            continue
        states = path_states(store, clock, t)
        used.update(s["id"] for s in states)
        groups.append({"id": t["id"], "kind": "path", "title": t["goal"], "done": sum(1 for s in states if s["ok"]),
                       "total": len(states), "spots": [spot_item(store, clock, s) for s in states]})
    rest = [r["id"] for r in store.db.execute(f"SELECT id FROM spots WHERE {PRACTISED}"
                                                " ORDER BY COALESCE(last_review, 0) DESC, title")
            if r["id"] not in used]
    if rest:
        groups.append({"id": "other", "kind": "other", "title": "其他知识点", "total": len(rest),
                       "spots": [spot_item(store, clock, s) for s in
                                 (spot_state(store, clock, i) for i in rest[:MAX_OTHER_SPOTS]) if s]})
    return {"groups": groups, "suggestion": suggestion(store, clock, groups, plan)}


def suggestion(store, clock, groups: list[dict], plan: list[dict]) -> dict | None:
    """先练什么：早报候选里第一件学习类的事 + 代码列出的理由（D76 ⑥）。"""
    item = next((c for c in plan if c["kind"] in LEARN_KINDS), None)
    if item is None:
        return None
    if item["kind"] == "goal_accept":
        g = next((x for x in groups if x["id"] == item["ref_id"]), None)
        title = g["title"] if g else item["title"]
        return {"kind": "accept", "title": title, "spot": None, "command": f"/测验 {title}",
                "reasons": [{"title": "每一步都达标了", "text": "差一道没见过的迁移题，独立答对就算完成。"}]}
    sp = spot_state(store, clock, item["ref_id"])
    if sp is None:
        return None
    spot = spot_item(store, clock, sp)
    group = next((g for g in groups if g["kind"] != "other" and any(s["id"] == spot["id"] for s in g["spots"])), None)
    reasons = []
    wrong = next((m for m in spot["misconceptions"] if m["status"] in mis.BLOCKING), None)
    if wrong:
        reasons.append({"title": "有一处误解没改掉" if wrong["status"] == "active" else "有一处误解等着复验", "text": wrong["text"]})
    if spot["retention"] is not None and spot["retention"] <= TARGET_R:
        reasons.append({"title": "快忘了", "text": f"估计还记得 {spot['retention'] * 100:.0f}%，低于 {TARGET_R * 100:.0f}% 的复习线。"})
    if spot["state"] == "new":
        reasons.append({"title": "还没学过", "text": "没有作答记录，先讲一遍再出题。"})
    if group:
        left = group["total"] - group["done"]
        when = f"，还剩 {group['days_left']} 天" if group.get("days_left") and group["days_left"] > 0 else ""
        reasons.append({"title": f"是「{group['title']}」的下一步", "text": f"还差 {left} 步达标{when}。"})
    learn = spot["state"] == "new"
    return {"kind": "learn" if learn else "practice", "title": spot["title"], "spot": spot["id"], "group": group["id"] if group else None,
            "command": f"给我讲讲「{spot['title']}」，讲完出一道题" if learn else f"/测验 {spot['title']}", "reasons": reasons}


def spot_detail(store, clock, spot_id: str, *, unlisted=lambda session: []) -> dict:
    sp = spot_state(store, clock, str(spot_id))
    if sp is None:
        raise ValueError(f"没有这个知识点：{spot_id}")
    asked = answers.by_event(store, sp["id"])
    events = [{"ts": e["ts"], "kind": e["kind"], "grade": e["grade"], "level": e["level_evidence"], "quote": e["quote"] or "",
               "qtype": e["qtype"], "hints": e["hint_level"], "result": e["result"],
               "probe": (e["source"] or "").startswith(PROBE), **asked.get(e["id"], {})}
              for e in store.db.execute("SELECT * FROM mastery_events WHERE spot_id = ? AND kind != 'exposure' AND voided_at IS NULL"
                                        " ORDER BY ts DESC, id DESC LIMIT 12", (sp["id"],))]
    prereqs = [spot_state(store, clock, i) for i in requires_of(store, sp["id"])]
    return {**spot_item(store, clock, sp), "events": events, "teaching": teaching.page_items(store, sp["id"], unlisted),
            "prereqs": [{"id": s["id"], "title": s["title"], "ok": bool(s["ok"])} for s in prereqs if s]}
