"""学习目标（D73 ③，⑫–⑭）：一条已确认的学习路径 + 截止日 + 验收 + 每周检查。

进度一律现算（同 D66 ④，不写回库）：
- 步骤达标 = spot level ≥ 2、R > 0.7、没有未解决的误解（`prereqs.spot_state`）；用户“缩范围”去掉的步骤不算。
- 每天该推进几步 = ceil(剩余步骤 ÷ 剩余天数)，每天重算，所以落后了第二天自动摊到剩下的日子里（“自动重排”）。
  落后的判定：按建目标到截止日线性推进，应完成的步数比实际多 1 步以上。
- 每天的量超过上限（默认 3 步，用户可以加量）就不硬塞：早报只排上限那么多，晚间问延期 / 缩范围 / 加量。
验收（⑬）：全部步骤达标后，早报提醒做一道验收题；/测验 这个目标 出一道锁死为“迁移”题型的题，
无提示答对才算通过（判分仍走 quiz_grade 的原话核对和 mastery 换算），通过后目标和路径都标成完成。
打不打扰仍按原规矩：这些内容只进早报计划、晚间消息和周报，不额外占主动消息配额。
"""
import math
from datetime import datetime

from ...personal.actions import Action
from ...personal.goals import (LEVELS, Template, commit, get_goal, goal_usage, live_goals, parse_deadline, propose,
                               update_constraints)
from ...personal.tasks import get_task, set_status
from ...tools import ToolError, params
from .paths import path_states
from .prereqs import norm

DAILY_CAP = 3                  # 每个学习目标每天最多排几步（用户可以用 /目标 cap 加量）
MAX_CAP = 6
ACCEPTANCE = "路径上每一步达标（掌握度 ≥ 2、保持率 > 0.7、没有未解决的误解），再加一道新情境迁移题无提示答对"


def path_of(store, goal: dict) -> dict | None:
    return get_task(store, goal["constraints"].get("path_id") or "")


def goal_for_path(store, path_id: str) -> dict | None:
    """包住这条路径、正在进行的学习目标（暂停的不算：暂停时路径照普通路径处理）。"""
    return next((g for g in live_goals(store, "learning")
                 if g["status"] == "active" and g["constraints"].get("path_id") == path_id), None)


def find_goal(store, text: str, *, exact: bool = False) -> dict | None:
    key, goals = norm(text), live_goals(store, "learning")
    if not key:
        return None
    hit = next((g for g in goals if key in (norm(g["goal"]), norm(g["id"]))), None)
    if hit or exact or len(key) < 2:
        return hit
    return next((g for g in goals if key in norm(g["goal"]) or norm(g["goal"]) in key), None)


def status(store, clock, goal: dict) -> dict:
    c = goal["constraints"]
    path = path_of(store, goal)
    skipped = set(c.get("skipped") or [])
    states = [s for s in path_states(store, clock, path) if s["id"] not in skipped] if path else []
    done = [s for s in states if s["ok"]]
    remaining = [s for s in states if not s["ok"]]
    now = clock.now()
    deadline = goal.get("deadline")
    days_left = None
    if deadline:
        end = datetime.fromtimestamp(deadline, now.tzinfo).date()
        days_left = (end - now.date()).days + 1             # 含今天；截止日当天还剩 1 天
    cap = int(c.get("daily_cap") or DAILY_CAP)
    quota = math.ceil(len(remaining) / days_left) if remaining and days_left and days_left > 0 else len(remaining)
    expected = 0
    if deadline and states:
        span = max(deadline - goal["created_at"], 1.0)
        frac = min(max((clock.time() - goal["created_at"]) / span, 0.0), 1.0)
        expected = math.floor(len(states) * frac)
    return {
        "goal": goal, "path": path, "states": states, "done": len(done), "total": len(states),
        "remaining": remaining, "days_left": days_left, "quota": quota, "cap": cap,
        "today": remaining[:min(quota, cap)], "overloaded": quota > cap,
        "behind": max(0, expected - len(done)), "path_ok": bool(states) and not remaining,
        "overdue": days_left is not None and days_left <= 0 and not c.get("passed_at"),
        "passed": bool(c.get("passed_at")),
    }


def active_statuses(store, clock) -> list[dict]:
    return [status(store, clock, g) for g in live_goals(store, "learning") if g["status"] == "active"]


def start_for_path(store, clock, path_id: str, title: str, deadline: str) -> dict:
    """D77 ⑥：用户在路径预览上点“按期限安排”，等同确认了草稿，直接建学习目标；每天上限按需要放宽，最多 MAX_CAP 步。"""
    draft = propose(store, clock, template="learning", title=title, path_id=path_id, deadline=deadline)
    res = commit(store, clock, draft["preview_id"])
    if not res.get("id"):
        raise ValueError(str(res.get("reason")))
    return {"goal_id": res["id"], "today": len(status(store, clock, get_goal(store, res["id"]))["today"])}


def fit_cap(store, clock, goal_id: str) -> None:
    """用户自己定过“学几天”的路径，每天的量就是他要的：上限放宽到够用，不再晚上问“排不开怎么办”。"""
    st = status(store, clock, get_goal(store, goal_id))
    if st["overloaded"] and st["path"] and (st["path"].get("constraints") or {}).get("days"):
        set_cap(store, clock, goal_id, min(MAX_CAP, st["quota"]))


# ---------------- 早报计划 ----------------
def plan_items(store, clock) -> tuple[list[dict], set[str], set[str]]:
    """给 planner：学习目标今天该推进的步骤（或验收提醒）、已经由目标接管的路径 id（planner 不再给它们排“下一步”），
    以及目标里所有没达标的步骤 spot（planner 不再把它们当“到期复习”另排：今天的已经在 items 里，其余排在以后几天）。"""
    items, covered, scheduled = [], set(), set()
    for st in active_statuses(store, clock):
        g = st["goal"]
        if st["path"] is None:
            continue
        covered.add(st["path"]["id"])
        scheduled.update(s["id"] for s in st["remaining"])
        if st["path_ok"]:
            items.append({"kind": "goal_accept", "title": f"学习目标「{g['goal'][:40]}」验收：做一道迁移题",
                          "detail": f"路径 {st['total']} 步都达标了，发 /测验 {g['goal'][:20]} 出一道新情境的题，无提示答对就算完成",
                          "ref_id": g["id"]})
            continue
        when = f"还剩 {st['days_left']} 天" if st["days_left"] and st["days_left"] > 0 else "已过截止日"
        extra = f"，落后 {st['behind']} 步，已按剩余天数重排" if st["behind"] else ""
        if len(st["today"]) > DAILY_CAP:          # 早报最多列 3 件事，当天的步骤名在说明里写全
            extra += "：" + "、".join(s["title"] for s in st["today"])
        for s in st["today"]:
            items.append({"kind": "goal_step", "title": f"学习目标「{g['goal'][:40]}」：{s['title']}",
                          "detail": f"{st['done']}/{st['total']} 步达标，{when}，今天 {len(st['today'])} 步{extra}"
                                    + ("，有未解决的误解" if s["blocking"] else "")
                                    + ("。还没学过：先让我讲一遍，再出题" if s["last_review"] is None else ""),
                          "ref_id": s["id"]})
    return items, covered, scheduled


# ---------------- 晚间询问 ----------------
def evening_section(store, clock) -> str | None:
    """日负担超上限、或过了截止日还没验收时，晚间问一句；三个选项都是用户自己发的命令。"""
    lines = []
    for st in active_statuses(store, clock):
        g = st["goal"]
        if st["overdue"]:
            lines.append(f"- 「{g['goal']}」已过截止日，还有 {len(st['remaining'])} 步没达标"
                         + ("、验收题还没做" if st["path_ok"] else "") + "。")
        elif st["overloaded"]:
            lines.append(f"- 「{g['goal']}」还剩 {len(st['remaining'])} 步、{st['days_left']} 天，每天要 {st['quota']} 步，"
                         f"超过了每天 {st['cap']} 步的上限。")
        else:
            continue
        lines.append(f"  → `/目标 deadline {g['id']} YYYY-MM-DD` 延期 · `/目标 skip {g['id']} 步骤名` 缩范围 · "
                     f"`/目标 cap {g['id']} 每天步数` 加量" + (f" · `/目标 close {g['id']}` 不学了" if st["overdue"] else ""))
    if not lines:
        return None
    return "**🎯 学习目标排不开了，怎么调整？**\n" + "\n".join(lines)


# ---------------- 调整（延期 / 缩范围 / 加量） ----------------
def extend(store, clock, goal_id: str, deadline_ts: float) -> dict:
    g = get_goal(store, goal_id)
    with store.db:
        store.db.execute("UPDATE tasks SET deadline = ?, updated_at = ? WHERE id = ?", (deadline_ts, clock.time(), g["id"]))
    return get_goal(store, g["id"])


def set_cap(store, clock, goal_id: str, cap: int) -> dict:
    if not 1 <= int(cap) <= MAX_CAP:
        raise ValueError(f"每天步数要在 1–{MAX_CAP} 之间")
    return update_constraints(store, clock, goal_id, daily_cap=int(cap))


def skip_step(store, clock, goal_id: str, step: str) -> tuple[dict, str]:
    """缩范围：把路径里的某一步从这个目标里去掉（路径本身不改）。至少要留一步。"""
    g = get_goal(store, goal_id)
    st = status(store, clock, g)
    key = norm(step)
    hit = next((s for s in st["states"] if norm(s["title"]) == key or norm(s["id"]) == key), None) or \
        next((s for s in st["states"] if len(key) >= 2 and (key in norm(s["title"]) or norm(s["title"]) in key)), None)
    if hit is None:
        raise ValueError(f"这个目标的路径里没有「{step}」。现在的步骤：" + "、".join(s["title"] for s in st["states"]))
    if len(st["states"]) <= 1:
        raise ValueError("至少要留一步；整个不想学了就 /目标 close。")
    g = update_constraints(store, clock, g["id"], skipped=[*(g["constraints"].get("skipped") or []), hit["id"]])
    return g, hit["title"]


# ---------------- 验收 ----------------
def acceptance_target(store, clock, goal: dict) -> str | None:
    """验收题考路径的目标概念；目标概念不在库里（还没沉淀）就考最后一步。"""
    path = path_of(store, goal)
    if path is None:
        return None
    target = (path.get("constraints") or {}).get("target_id")
    steps = [s["id"] for s in status(store, clock, goal)["states"]]
    return target if target in steps else (steps[-1] if steps else None)


def record_acceptance(store, clock, goal_id: str, *, result: str, hints: int) -> tuple[str, bool]:
    """quiz_grade 之后调用：无提示答对且路径仍全部达标 → 目标和路径标成完成。返回（给用户的话，这次通过了没有）。"""
    try:
        g = get_goal(store, goal_id)
    except Exception:
        return "", False
    if g["status"] != "active":
        return "", False
    st = status(store, clock, g)
    if result != "correct" or hints:
        why = "用了提示" if result == "correct" else "没有答对"
        return f"这道是学习目标「{g['goal']}」的验收题，这次{why}，不算通过；过一两天再发 /测验 {g['goal'][:20]} 试一次。", False
    if not st["path_ok"]:
        return f"迁移题答对了，但路径里还有 {len(st['remaining'])} 步没达标，学习目标「{g['goal']}」暂不算完成。", False
    update_constraints(store, clock, g["id"], passed_at=clock.time())
    set_status(store, clock, g["id"], "done")
    if st["path"] is not None and st["path"]["status"] == "active":
        set_status(store, clock, st["path"]["id"], "done")
    return f"学习目标「{g['goal']}」验收通过：路径 {st['total']} 步全部达标，迁移题无提示答对。目标已完成。", True


def withdraw_acceptance(store, clock, goal_id: str) -> str:
    """让它通过的那道验收题作废或改判了（D93）：目标和路径回到进行中。用户后来自己关掉的不动。"""
    try:
        g = get_goal(store, goal_id)
    except ToolError:
        return ""
    if g["status"] != "done" or not g["constraints"].get("passed_at"):
        return ""
    update_constraints(store, clock, g["id"], passed_at=None)
    set_status(store, clock, g["id"], "active")
    path = path_of(store, g)
    if path is not None and path["status"] == "done":
        set_status(store, clock, path["id"], "active")
    return f"学习目标「{g['goal']}」是靠这道题验收通过的，现在回到进行中，要再考一次。"


# ---------------- 每周检查（进周一早报，不调模型） ----------------
def weekly_digest(store, clock, goal: dict) -> str:
    st = status(store, clock, goal)
    head = f"**🎯 {goal['goal']} · 本周检查**（{st['done']}/{st['total']} 步达标"
    head += f"，还剩 {st['days_left']} 天）" if st["days_left"] and st["days_left"] > 0 else "，已过截止日）"
    lines = [head]
    if st["path_ok"]:
        lines.append(f"- 路径都达标了，差一道验收题：发 /测验 {goal['goal'][:20]}。")
    else:
        lines.append(f"- 接下来：" + "、".join(s["title"] for s in st["remaining"][:4])
                     + (f" 等 {len(st['remaining'])} 步" if len(st["remaining"]) > 4 else ""))
        lines.append(f"- 按剩余天数，每天 {st['quota']} 步" + (f"（超过上限 {st['cap']} 步，晚间会问你怎么调）" if st["overloaded"] else ""))
        if st["behind"]:
            lines.append(f"- 比按时推进落后 {st['behind']} 步，已经摊进后面的日子。")
    lines.append(f"- 自主档位：{LEVELS.get(goal['constraints'].get('autonomy'), '?')}")
    return "\n".join(lines)


def run_weekly(store, clock) -> list[int]:
    """每个进行中的学习目标写一份周报（goal_runs.digest），周一早报带上。"""
    ids = []
    for g in live_goals(store, "learning"):
        if g["status"] != "active":
            continue
        now = clock.time()
        with store.db:
            ids.append(store.db.execute(
                "INSERT INTO goal_runs(goal_id, trigger, started_at, finished_at, status, digest) VALUES (?, 'weekly', ?, ?, 'ok', ?)",
                (g["id"], now, now, weekly_digest(store, clock, g))).lastrowid)
    return ids


def describe(store, clock, goal: dict) -> str:
    """goal_list 里学习目标后面的一小段进度。"""
    st = status(store, clock, goal)
    if st["passed"]:
        return "，已验收"
    if st["path_ok"]:
        return f"，{st['done']}/{st['total']} 步达标，待验收"
    return f"，{st['done']}/{st['total']} 步达标" + (f"，落后 {st['behind']} 步" if st["behind"] else "")


# ---------------- 目标模板（D73，底座的目标框架按它建草稿、列目标、出详情页） ----------------
def _draft(store, clock, *, path_id: str = "", deadline: str = "") -> dict:
    path = get_task(store, path_id.strip()) if path_id else None
    if path is None or path["kind"] != "path" or path["status"] != "active":
        raise ToolError("学习目标要包住一条已确认的学习路径：先用 learn_path 规划并让用户确认，再把路径 id 传进来。")
    if any(g["constraints"].get("path_id") == path["id"] for g in live_goals(store, "learning")):
        raise ToolError(f"路径 {path['id']} 已经有一个学习目标了。")
    return {"path_id": path["id"], "path_goal": path["goal"], "acceptance": ACCEPTANCE, "deadline": parse_deadline(deadline, clock)}


def _preview(p: dict, clock) -> list[str]:
    return [f"**学习路径**：{p['path_goal']}（{p['path_id']}）",
            f"**截止**：{datetime.fromtimestamp(p['deadline'], clock.now().tzinfo):%Y-%m-%d}", f"**验收**：{p['acceptance']}"]


def _started(store, clock, goal: dict, vault) -> str:
    """路径的 30 天 TTL 询问交给目标的截止日管，免得晚间问两遍；用户定过“学几天”的，每天的量放宽到够用。"""
    with store.db:
        store.db.execute("UPDATE tasks SET expires_at = NULL, updated_at = ? WHERE id = ?",
                         (clock.time(), goal["constraints"]["path_id"]))
    fit_cap(store, clock, goal["id"])
    return "每天的计划会按剩余天数分摊这条路径。"


def _summary(store, clock, g: dict) -> dict:
    st = status(store, clock, g)
    return {k: st[k] for k in ("done", "total", "days_left", "behind", "path_ok", "passed", "overdue", "overloaded")}


def _detail(store, clock, g: dict, vault) -> dict:
    st, c = status(store, clock, g), g["constraints"]
    today = {s["id"] for s in st["today"]}
    return {"path_id": c.get("path_id"), "acceptance": c.get("acceptance"),
            "progress": {k: st[k] for k in ("done", "total", "days_left", "quota", "cap", "behind", "path_ok", "passed",
                                            "overdue", "overloaded")},
            "steps": [{"title": s["title"], "ok": bool(s["ok"]), "today": s["id"] in today, "seen": s["last_review"] is not None,
                       "level": int(s["level"] or 0), "retention": round(float(s["R"]), 3), "blocking": bool(s["blocking"])}
                      for s in st["states"]],
            "skipped_steps": len(c.get("skipped") or [])}


TEMPLATE = Template(
    label="学习目标", limit=5, when="path_id 是一条已确认的学习路径，deadline 写 YYYY-MM-DD", ask="学习：截止日",
    params={"path_id": {"type": "string"}, "deadline": {"type": "string"}},
    draft=_draft, preview=_preview, started=_started, line=describe, summary=_summary, detail=_detail,
    usage="deadline <id> YYYY-MM-DD 延期 · skip <id> <步骤> 缩范围 · cap <id> <每天步数> 加量")


# ---------------- 三种调整（/目标 deadline|skip|cap，模型调要审批） ----------------
def make_actions(store, clock) -> list[Action]:
    def learning_goal(goal_id: str) -> dict:
        g = get_goal(store, goal_id)
        if g["constraints"].get("template") != "learning":
            raise ToolError("只有学习目标能延期 / 缩范围 / 加量。")
        return g

    def deadline(goal_id: str, deadline: str) -> str:
        g = extend(store, clock, learning_goal(goal_id)["id"], parse_deadline(deadline, clock))
        return f"学习目标 {g['id']} 的截止日改到 {datetime.fromtimestamp(g['deadline'], clock.now().tzinfo):%Y-%m-%d}，明天起按新日期分摊。"

    def cap(goal_id: str, per_day: int) -> str:
        g = learning_goal(goal_id)
        try:
            set_cap(store, clock, g["id"], int(per_day))
        except (ValueError, TypeError) as e:
            raise ToolError(str(e))
        return f"学习目标 {g['id']} 每天最多排 {int(per_day)} 步。"

    def skip(goal_id: str, step: str) -> str:
        g = learning_goal(goal_id)
        try:
            _, title = skip_step(store, clock, g["id"], step)
        except ValueError as e:
            raise ToolError(str(e))
        return f"「{title}」不再算进学习目标 {g['id']}（路径本身没改，验收也不考它）。"

    def parse(key: str, build):
        def go(arg: str) -> dict | None:
            w = arg.split()
            if not w or w[0] != key:
                return None
            if len(w) < 3:
                raise ToolError(goal_usage())
            return build(w)
        return go

    return [
        Action("goal_deadline", "学习目标延期：deadline 写 YYYY-MM-DD。用户明确说要延期时用。", deadline,
               params(["goal_id", "deadline"], goal_id="string", deadline="string"), "/目标",
               parse("deadline", lambda w: {"goal_id": w[1], "deadline": w[2]}),
               describe=lambda a: f"把学习目标 {a.get('goal_id')} 的截止日改到 {a.get('deadline')}"),
        Action("goal_cap", "学习目标加量：每天最多排几步（1–6）。用户说每天能多学一点时用。", cap,
               params(["goal_id", "per_day"], goal_id="string", per_day="integer"), "/目标",
               parse("cap", lambda w: {"goal_id": w[1], "per_day": int(w[2]) if w[2].isdigit() else 0}),
               describe=lambda a: f"学习目标 {a.get('goal_id')} 每天最多排 {a.get('per_day')} 步"),
        Action("goal_skip", "学习目标缩范围：把路径里的某一步从这个目标里去掉（路径本身不改，验收也不考它）。", skip,
               params(["goal_id", "step"], goal_id="string", step="string"), "/目标",
               parse("skip", lambda w: {"goal_id": w[1], "step": " ".join(w[2:])}),
               describe=lambda a: f"学习目标 {a.get('goal_id')} 去掉「{a.get('step')}」这一步"),
    ]
