"""桌面端“我的画像”页（D76，第一版只读）：把学习状态和生活信息拼到一个人身上。

只读 memory.db：不建表、不写库、不调模型。页面按钮只做跳转，或把一句话填进输入框由用户自己发。
- 核心画像的每一行截出开头一句当短语（gist），原文在前端点开看；不让模型润色，免得画像里出现用户没说过的话。
- 掌握度、保持率、误解都用现成的判定（prereqs.spot_state），这里只多给一个展示用的状态。
- “先练什么”取早报候选（planner.plan_candidates）里第一件学习类的事，两处不会给出不同的建议。
- 日历单独一条请求（要联网），只给起止时间，标题和地点不出网关（D76 ⑦）。
学习、生活两边都给：这是用户看自己的数据，不是召回（同记忆页）。
"""
import re
from datetime import date, datetime, time, timedelta

from . import learning
from .daily.planner import plan_candidates
from .daily.sources.calendar import parse_ics
from .goals import live_goals
from .memory.core import SIDE_BLOCKS
from .memory.scope import GLOBAL, LABEL, SPACES, quota
from .memory_view import memory_item, recall_index
from .profile import PROFILE_BLOCKS, split_lines
from .vault import misconceptions as mis
from .vault.mastery import TARGET_R
from .vault.paths import active_paths, path_states, step_focus
from .vault.placeholders import PRACTISED
from .vault.prereqs import requires_of, spot_state

LEARN_KINDS = ("goal_accept", "goal_step", "review_spot", "path_step")
GIST_MAX = 30
MAX_OTHER_SPOTS = 60
WEEK_DAYS = 7
EVENING_FROM = "18:00"
MIN_SLOT = 15                     # 短于 15 分钟的空档不算空档

_BULLET = re.compile(r"^(?:[-*+•]\s+|\d+[.)、]\s+)")
_TAIL_DATE = re.compile(r"\s*[（(]\s*(\d{4}-\d{2}-\d{2})\s*[)）]\s*$")
_NOTE = re.compile(r"[（(][^（()）]*\d{4}-\d{2}(?:-\d{2})?[^（()）]*[)）]")    # “（2026-11-02 告知）”这类记录说明
_HEAD_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*(?:起|[:：])?\s*")
_SUBJECT = re.compile(r"^用户(?:的|(?!体验|画像|名|数据|界面|态|量|端))\s*")   # “用户体验”这类词不拆
_SAID = re.compile(r"^(?:自述|提出|决定|告知|反馈|明确)[:：]\s*")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# 环境路径、变量名：是给 agent 干活用的配置，不是“你是谁”，排到最后
_SETUP = re.compile(r"[A-Za-z]:\\|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b")


def gist(line: str) -> dict:
    """核心画像的一行 → {text: 开头一句, date, setup}。只截取、不改写。"""
    s = re.sub(r"\*\*|`", "", _BULLET.sub("", line)).strip()
    dates = _DATE.findall(s)
    s = _TAIL_DATE.sub("", s)
    s = _HEAD_DATE.sub("", s)
    s = _NOTE.sub("", s)
    s = _SAID.sub("", _SUBJECT.sub("", s)).strip()
    cut = next((m.start() for m in re.finditer(r"[，。；;！？（(\n]|,\s", s) if m.start() >= 3), len(s))
    head = s[:cut].rstrip(" ：:、")
    if len(head) > GIST_MAX:
        head = head[:GIST_MAX].rstrip() + "…"
    return {"text": head or line.strip()[:GIST_MAX], "date": max(dates) if dates else None, "setup": bool(_SETUP.search(line))}


def core_lines(store) -> dict[str, list[dict]]:
    """三个核心块的短语。当前关注按日期从新到旧；其余保持原顺序，配置条目排最后。"""
    out = {}
    for label in PROFILE_BLOCKS:
        rows = [{"id": f"{label}:{i}", "block": label, "full": ln, **gist(ln)}
                for i, ln in enumerate(split_lines((store.block(label) or {}).get("value", "")))]
        if label == "current_focus":
            rows.sort(key=lambda r: r["date"] or "", reverse=True)
        rows.sort(key=lambda r: r["setup"])            # sort 是稳定的
        out[label] = rows
    return out


# ---------------- 学习 ----------------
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


def _study(store, clock) -> dict:
    groups, used, covered = [], set(), set()
    for g in live_goals(store, "learning"):
        st = learning.status(store, clock, g)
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
    return {"groups": groups, "suggestion": suggestion(store, clock, groups)}


def suggestion(store, clock, groups: list[dict]) -> dict | None:
    """先练什么：早报候选里第一件学习类的事 + 代码列出的理由（D76 ⑥）。"""
    item = next((c for c in plan_candidates(store, clock) if c["kind"] in LEARN_KINDS), None)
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


def spot_detail(store, clock, spot_id: str) -> dict:
    sp = spot_state(store, clock, str(spot_id))
    if sp is None:
        raise ValueError(f"没有这个知识点：{spot_id}")
    events = [{"ts": e["ts"], "kind": e["kind"], "grade": e["grade"], "level": e["level_evidence"], "quote": e["quote"] or "",
               "qtype": e["qtype"], "hints": e["hint_level"], "result": e["result"]}
              for e in store.db.execute("SELECT * FROM mastery_events WHERE spot_id = ? AND kind != 'exposure'"
                                        " ORDER BY ts DESC, id DESC LIMIT 12", (sp["id"],))]
    prereqs = [spot_state(store, clock, i) for i in requires_of(store, sp["id"])]
    return {**spot_item(store, clock, sp), "events": events,
            "prereqs": [{"id": s["id"], "title": s["title"], "ok": bool(s["ok"])} for s in prereqs if s]}


# ---------------- 生活 ----------------
def _life(store, clock, modules, jobs) -> dict:
    idx = recall_index(store)
    facts = [{**memory_item(store, m, idx), "short": gist(m["text"])["text"]} for m in store.select(("fact",), spaces=["life"])]
    now = clock.now()
    ledger = None
    if modules is None or "ledger" in modules:
        from .life.ledger import month_summary
        s = month_summary(store, now.strftime("%Y-%m"), now.tzinfo)
        ledger = {"month": now.month, "count": s["count"], "totals": s["totals"], "budgets": s["budgets"]}
    rows = sorted((j for j in jobs if not j.builtin and j.enabled and j.next_run), key=lambda j: j.next_run)
    return {"facts": facts, "ledger": ledger,
            "reminders": [{"name": j.name, "at": j.next_run, "repeat": j.kind != "once"} for j in rows[:20]]}


# ---------------- 谁能看到 ----------------
def _visibility(store, core: dict, k: int = 8) -> dict:
    """自动召回的真实规则（D79）。列是“这句话在说学习 / 在说生活”，格子是：
    always 每次都带；main 主边，按相关度挑；few 次要的一边，最多带几条；none 不带。
    名额直接取 scope.quota，和召回用的是同一份，不会写一套做一套。"""
    counts = {s: 0 for s in (*SPACES, GLOBAL)}
    for m in store.select():
        counts[m.get("space") or SPACES[0]] = counts.get(m.get("space") or SPACES[0], 0) + 1
    spots = store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0]
    side = {v: k for k, v in SIDE_BLOCKS.items()}
    rows = [{"name": "通用画像", "count": sum(len(v) for k, v in core.items() if k not in side),
             "how": dict.fromkeys(SPACES, "always")}]
    rows += [{"name": f"{LABEL[s]}画像", "count": len(core[b]), "how": {x: "always" if x == s else "none" for x in SPACES}}
             for s, b in SIDE_BLOCKS.items()]
    rows.append({"name": "通用记忆", "count": counts[GLOBAL], "how": dict.fromkeys(SPACES, "main")})
    rows += [{"name": f"{LABEL[s]}记忆", "count": counts[s], "how": {x: "main" if x == s else "few" for x in SPACES}} for s in SPACES]
    rows.append({"name": "知识点和误解", "count": spots, "how": {"study": "main", "life": "none"}})
    q = quota("study", k)
    return {"spaces": {s: LABEL[s] for s in SPACES}, "rows": rows, "quota": {"main": q["main"], "few": q["life"]}}


def overview(store, clock, *, quiet=("23:00", "08:00"), modules=None, jobs=(), calendar: bool = False) -> dict:
    now = clock.now()
    core = core_lines(store)
    on = modules is None or "learning" in modules
    return {"now": clock.time(), "today": now.date().isoformat(), "hour": round(now.hour + now.minute / 60, 3),
            "quiet": list(quiet), "core": core, "study": _study(store, clock) if on else None,
            "life": _life(store, clock, modules, jobs), "visibility": _visibility(store, core), "calendar": calendar}


# ---------------- 日历（单独请求） ----------------
def _hour(ts: float, day_start: datetime) -> float:
    return round(min(max((ts - day_start.timestamp()) / 3600, 0.0), 24.0), 3)


def _hhmm(text: str) -> float:
    hh, mm = text.split(":")
    return int(hh) + int(mm) / 60


def longest_free(busy: list[list[float]], start: float, end: float) -> list[float] | None:
    """[start, end) 里最长的一段空闲；busy 是已合并、排好序的小时区间。一样长取早的。"""
    best, t = None, start
    for a, b in [*busy, [end, end]]:
        a = min(a, end)
        if a - t >= MIN_SLOT / 60 and (best is None or a - t > best[1] - best[0] + 1e-9):
            best = [round(t, 3), round(a, 3)]
        t = max(t, b)
    return best


def week_calendar(ics_texts: list[str], now: datetime, *, quiet=("23:00", "08:00"), days: int = WEEK_DAYS) -> list[dict]:
    """从今天起一周：每天的忙碌区间（小时数）和晚上最长的空档。标题、地点不返回；全天日程只给个数，不当作没空。"""
    q = _hhmm(quiet[0])
    evening = _hhmm(EVENING_FROM)
    night = q if q > evening else 24.0            # 安静时段从半夜之后开始（比如 00:30）时，算到 24 点
    out = []
    for i in range(days):
        d: date = now.date() + timedelta(days=i)
        start = datetime.combine(d, time(0, 0), tzinfo=now.tzinfo)
        merged, all_day = [], 0
        events = [ev for text in ics_texts for ev in parse_ics(text, d, tz=now.tzinfo)]
        for ev in sorted(events, key=lambda e: e["start_ts"]):
            if ev.get("all_day"):
                all_day += 1
                continue
            a, b = _hour(float(ev["start_ts"]), start), _hour(float(ev["end_ts"]), start)
            if b <= a:
                continue
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        t0 = max(evening, now.hour + now.minute / 60) if i == 0 else evening
        out.append({"date": d.isoformat(), "weekday": d.weekday(), "busy": merged, "all_day": all_day,
                    "slot": longest_free(merged, t0, night)})
    return out
