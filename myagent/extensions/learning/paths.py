"""学习路径（D66 ③–⑤，D77 修订）：“要学会 X，按什么顺序学”。

分工：期限由代码从用户的话里解析；模型只在目标没有确认过的先修时调一次，列出要学的步骤（不限于库里已有的）；
步数上限、剔掉不像知识点的步骤、对上已有 spot、先修在前、达标判定、进度都由代码算，进度在读取时现算、不存状态。
预览确认只能由用户做（卡片或 /路径 confirm），确认后存成 tasks(kind='path')：
库里没有的步骤建占位知识点（placeholders.py），推断的边写进 agent 拥有的 spot 的 frontmatter（用户改过的只留提议）。
"""
import calendar
import json
import logging
import re
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from ...llm import parse_json
from ...personal.cards import button, card
from ...personal.goals import live_goals
from ...personal.tasks import create_task, get_task, list_tasks, set_status
from . import placeholders
from ...personal.vault import parse_frontmatter
from .prereqs import (add_inferred, closure, curated_edges, index_requires, norm, order_by_teaching, order_steps,
                      requires_of, spot_state, write_requires)

log = logging.getLogger("myagent.vault.paths")

PATH_TTL_DAYS = 30          # 路径任务 30 天后在晚间问一次“继续 / 改期 / 关闭”（D41）
DEFAULT_STEPS, MAX_STEPS = 8, 10
STEPS_PER_DAY = 6           # 和学习目标的每日上限 learning.MAX_CAP 一致（tests 核对）
LATE_HOUR = 18              # 这个点以后说“N 天”，从明天算第一天

PATH_PROMPT = """你是学习路径规划助手。用户用 <goal> 说了想学什么、学到什么程度、有多少时间。请排出学习步骤。
要求：
1. steps 按学习顺序排，最多 <limit> 个；时间紧就只留对目标最要紧的，放不下的重要内容把名字写进 dropped。
2. 每一步是一个能单独讲清、也能单独出一道题的知识点，name 用简短的名词短语（不超过 20 个字），要具体（写“RDB 与 AOF 持久化”，不要写“进阶内容”）。
   不要写活动（刷题、自测、复习、做项目），不要把用户的整句话当成知识点。
3. 步骤是主题本身的内容。前置知识默认用户已经会，绕不开的才放在最前面，最多 2 个。如果 <goal> 本身就是一个概念，把它放在最后一步。
4. focus 用一句话写这一步要学到什么（不超过 40 个字）；requires 只写本列表里必须先学的步骤名，没有就给空列表。
5. <existing> 是用户已经有的知识点：意思相同的一律用里面的原名。
6. topic 是主题的短名字（不超过 15 个字，不带期限）；outcome 是用户说的要学到什么程度，没说就留空，不要自己编。
只输出 JSON：{"topic": "...", "outcome": "...", "steps": [{"name": "...", "focus": "...", "requires": ["..."]}], "dropped": ["..."]}"""

# ---------------- 期限（D77 ①：代码解析，不交给模型） ----------------
_CN = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"两": 2}
_NUM = r"(\d{1,3}|[一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])"
_NOT = r"(?<![每第前近上过了\d一二两三四五六七八九十])"
_PAST = r"(?!\s*了)"                                                       # “学两周了”是已经过去的时间
_PER_DAY = r"(?!\s*(?:学|花|抽)?\s*(?:\d|[一二两三四五六七八九十半])+\s*(?:个)?\s*(?:小时|分钟|h|H|节|道))"     # “一天两小时”说的是每天的量
_DONE = r"(?:学完|学会|搞定|搞懂|弄懂|弄完|看完|掌握|速成|过一遍)"
_DAYS = re.compile(_NOT + _NUM + r"\s*(?:天|日)(?!前)" + _PAST + _PER_DAY)
_WEEKS = re.compile(_NOT + _NUM + r"\s*(?:个)?\s*(?:周|星期|礼拜)" + _PAST)
_MONTHS = re.compile(_NOT + _NUM + r"\s*个月" + _PAST)
# 没写年份时只认“3 月 5 日”和“3/5 前”：“3-5 天”“1/2”不是日期
_ABS = re.compile(r"(?<!\d)(?:(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})(?!\d)|()(\d{1,2})\s*月\s*(\d{1,2})(?!\d)"
                  r"|()(\d{1,2})[-/](\d{1,2})(?=\s*[日号]?\s*(?:之前|以前|前|截止)))")
_WEEKDAY = re.compile(r"(?<![每个上\d一二两三四五六七八九十])(下下|下|这|本)?个?(?:周|星期|礼拜)([一二三四五六日天末])")
_WEEK = re.compile(r"(下|这|本)个?(?:周|星期|礼拜)(前|之前)?")
_NEAR = re.compile(r"(今天|今晚|明天|后天)(?=(?:之|以)?[内前]|.{0,16}?" + _DONE + ")")


def _num(s: str) -> int:
    if s.isdigit():
        return int(s)
    if "十" in s:
        a, b = s.split("十")
        return (_CN[a] if a else 1) * 10 + (_CN[b] if b else 0)
    return _CN[s]


# “一天学完，但不是今天学”：一天是用量，不是期限（D77 ⑨）
_LATER = re.compile(r"不是(?:今天|现在|马上)|(?:今天|现在|暂时)(?:先)?不(?:学|开始|排|设|定)|先不(?:开始|排|设|定)|不(?:要|用|想|需要)?(?:现在|急|马上)"
                    r"|不(?:要|用|想|需要)?(?:设|定|排|限)\S{0,4}(?:截止|期限|日期|时间)|没有?(?:截止|期限)"
                    r"|(?:想学|有空|有时间)(?:的)?(?:时候|时)?(?:我)?再|(?:以后|之后|到时候)再|改天|过(?:几|两|些)天")
_BEGIN = re.compile(r"(?<!不)(?<!不是)从?((?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]?|(?:下下|下|这|本)?个?(?:周|星期|礼拜)[一二三四五六日天末]"
                    r"|今天|明天|后天)\s*(?:再|才|就)?\s*(?:开始|起)")


def _day_named(s: str, today: date) -> date | None:
    """句子里点名的某一天：几月几日、周几。"""
    for m in _ABS.finditer(s):
        y, mo, d = (g for g in m.groups() if g is not None)
        try:
            day = date(int(y or today.year), int(mo), int(d))
            if day < today and not y:
                day = date(today.year + 1, int(mo), int(d))
        except ValueError:
            continue
        if day >= today:
            return day
    monday = today - timedelta(days=today.weekday())
    m = _WEEKDAY.search(s)
    if m:
        idx = "一二三四五六日".find(m.group(2).replace("天", "日").replace("末", "日"))
        weeks = {"下下": 2, "下": 1}.get(m.group(1), 0)
        day = monday + timedelta(days=idx + 7 * weeks)
        return day if day >= today else day + timedelta(days=7)
    return None


def parse_schedule(text: str, now: datetime, *, no_deadline: bool = False) -> tuple[date | None, int | None]:
    """从一句话里认（哪天学完, 学几天），认不出的给 None。“N 天”从今天算第一天（LATE_HOUR 以后从明天算）；
    说了“不是今天学 / 以后再学”时只有学几天，没有期限。"""
    today, s = now.date(), " ".join(str(text or "").split())
    start = today + timedelta(days=1 if now.hour >= LATE_HOUR else 0)
    begin = _BEGIN.search(s)
    if begin:
        near = {"今天": 0, "明天": 1, "后天": 2}.get(begin.group(1))
        start = today + timedelta(days=near) if near is not None else _day_named(begin.group(1), today) or start
        s = s[:begin.start()] + " " + s[begin.end():]
    n = next((v for rx, unit in ((_DAYS, 1), (_WEEKS, 7), (_MONTHS, 30))
              if (m := rx.search(s)) and (v := _num(m.group(1)) * unit) > 0), None) or (1 if re.search(_NOT + "半天", s) else None)
    end = _day_named(s, today)
    if end is None and not begin and _LATER.search(s):
        no_deadline = True
    if end is None and not no_deadline:
        end = start + timedelta(days=n - 1) if n else _loose_end(s, today)
    if no_deadline or end is None:
        return None, n
    return end, max(1, (end - start).days + 1)


def parse_deadline(text: str, now: datetime) -> date | None:
    return parse_schedule(text, now)[0]


def _loose_end(s: str, today: date) -> date | None:
    """“这周 / 下周前 / 月底 / 今天学完”。"""
    monday = today - timedelta(days=today.weekday())
    if m := _WEEK.search(s):
        return monday + timedelta(days=13 if m.group(1) == "下" and not m.group(2) else 6)
    if "月底" in s:
        return today.replace(day=calendar.monthrange(today.year, today.month)[1])
    if m := _NEAR.search(s):
        return today + timedelta(days={"明天": 1, "后天": 2}.get(m.group(1), 0))
    return None


def step_limit(days: int | None) -> int:
    return DEFAULT_STEPS if days is None else min(MAX_STEPS, days * STEPS_PER_DAY)


def spot_lookup(store, vault_root: Path | None = None) -> dict[str, str]:
    """标题 / 文件名 / 别名（读 frontmatter）→ spot id。别名只有给了 vault_root 才读。"""
    out: dict[str, str] = {}
    for r in store.db.execute("SELECT id, title, path FROM spots"):
        out.setdefault(norm(r["title"]), r["id"])
        if r["path"]:
            out.setdefault(norm(Path(r["path"]).stem), r["id"])
            if vault_root:
                fp = Path(vault_root) / r["path"]
                if fp.is_file():
                    meta, _ = parse_frontmatter(fp.read_text(encoding="utf-8", errors="replace"))
                    for a in meta.get("aliases") or []:
                        out.setdefault(norm(a), r["id"])
    return out


def match_spot(store, text: str, lookup: dict[str, str]) -> str | None:
    """先精确匹配标题 / 别名，再退到“互相包含”（标题至少 2 个字，免得单字乱配）。"""
    key = norm(text)
    if not key:
        return None
    if key in lookup:
        return lookup[key]
    for name, sid in lookup.items():
        if len(name) >= 2 and (name in key or key in name):
            return sid
    return None


_ACTIVITY = re.compile(r"刷题|自测|自检|模拟面试|模拟题|面试题|做项目|实战演练|查漏补缺|学习计划|^(?:复习|总结|回顾|练习)|(?:复习|练习)$")
_SENTENCE = re.compile(r"路径|路线|规划|计划|想学|学完|怎么学|安排")        # 目标是一句要求，不是一个概念名
_ASK = re.compile(r"^(?:请|帮我|给我|我|想要|想|要|规划|安排|制定|一条|一下|学习|学会|弄懂|搞懂|掌握|了解|学|的|路径|路线|\s)+")


def _text(store, value, limit: int) -> str:
    s = " ".join(str(value or "").split())[:limit]
    return "" if store.check_write(s) else s


async def infer_steps(llm, store, goal: str, limit: int) -> dict:
    """调一次模型列步骤，再由代码收拾：剔掉活动、整句话和不可复习的词，去重，超出上限的挪到 dropped。"""
    existing = "\n".join(f"- {r['title']}" for r in store.db.execute("SELECT title FROM spots ORDER BY title LIMIT 200"))
    raw = await llm.complete([{"role": "system", "content": PATH_PROMPT},
                              {"role": "user", "content": f"<goal>{goal}</goal>\n<limit>{limit}</limit>\n"
                                                          f"<existing>\n{existing or '（无）'}\n</existing>"}], json_mode=True)
    data = parse_json(raw)
    data = data if isinstance(data, dict) else {}
    steps, seen = [], ({norm(goal)} if _SENTENCE.search(goal) else set())
    for x in data.get("steps") or []:
        name = placeholders.clean_name(store, x.get("name")) if isinstance(x, dict) else None
        if name is None or norm(name) in seen or _ACTIVITY.search(name):
            continue
        seen.add(norm(name))
        steps.append({"name": name, "focus": _text(store, x.get("focus"), 80),
                      "requires": [str(r) for r in x.get("requires") or [] if str(r).strip()]
                      if isinstance(x.get("requires"), list) else []})
    dropped = data.get("dropped") if isinstance(data.get("dropped"), list) else []
    names = [s["name"] for s in steps[limit:]] + [n for n in (placeholders.clean_name(store, d) for d in dropped) if n]
    return {"topic": _text(store, data.get("topic"), 30), "outcome": _text(store, data.get("outcome"), 60),
            "steps": steps[:limit], "dropped": list(dict.fromkeys(names))[:6]}


async def plan_path(llm, store, clock, goal: str, *, vault_root: Path | None = None,
                    no_deadline: bool = False) -> dict:
    """生成路径预览（不落任务、不建占位）。目标就是库里的概念且有 curated 先修时直接用，不调模型。"""
    goal = " ".join(str(goal or "").split())[:200]
    if not goal:
        raise ValueError("要说明想学什么，比如：/路径 RLHF")
    now = clock.now()
    end, room = parse_schedule(goal, now, no_deadline=no_deadline)      # room：真正用来学的天数，定步数上限
    days = (end - now.date()).days + 1 if end else None
    lookup = spot_lookup(store, vault_root)
    target = lookup.get(norm(goal)) or lookup.get(norm(_ASK.sub("", goal)))
    edges = curated_edges(store)
    inferred: list[tuple[str, str, str]] = []      # (src_id, dst_id, dst_title)，两头都是库里已有的
    topic, outcome, dropped = "", "", []
    used_model = not (target and requires_of(store, target))
    if not used_model:
        states = order_steps(store, clock, [target] + closure(store, target, edges), edges)
        steps = [{"id": s["id"], "title": s["title"], "focus": ""} for s in states]
        topic = spot_state(store, clock, target)["title"]
    else:
        plan = await infer_steps(llm, store, goal, step_limit(room))
        topic, outcome, dropped = plan["topic"], plan["outcome"], plan["dropped"]
        key_of = {norm(s["name"]): lookup.get(norm(s["name"])) or f"new:{norm(s['name'])}" for s in plan["steps"]}
        nodes: dict[str, dict] = {}
        local: list[tuple[str, str]] = []
        for s in plan["steps"]:
            k = key_of[norm(s["name"])]
            nodes.setdefault(k, {"id": None if k.startswith("new:") else k, "title": s["name"], "focus": s["focus"]})
            local += [(k, d) for d in (key_of.get(norm(r)) for r in s["requires"]) if d and d != k]
        if target and nodes:      # 目标概念一定在，而且排最后
            local += [(target, k) for k in nodes if k != target]
            own = nodes.pop(target, None) or {"id": target, "title": "", "focus": ""}
            nodes[target] = own
        # 已有知识点里确认过、还没达标的先修补在前面
        extra = [d for k in list(nodes) if not k.startswith("new:") for d in closure(store, k, edges)
                 if d not in nodes and not (spot_state(store, clock, d) or {"ok": True})["ok"]]
        nodes = {**{d: {"id": d, "title": "", "focus": ""} for d in extra}, **nodes}
        order = order_by_teaching(list(nodes), edges + local)
        steps = [nodes[k] for k in order]
        for s in steps:
            if s["id"]:
                s["title"] = spot_state(store, clock, s["id"])["title"]
        titles = {s["id"]: s["title"] for s in steps if s["id"]
                  and not placeholders.is_placeholder(spot_state(store, clock, s["id"]))}      # 没有笔记就没地方写 requires
        said = {(key_of[norm(s["name"])], key_of.get(norm(r))) for s in plan["steps"] for r in s["requires"]}
        inferred = [(a, b, titles[b]) for a, b in dict.fromkeys(local) if (a, b) in said and a in titles and b in titles]
        for src, dst, title in inferred:
            add_inferred(store, clock, src, dst, title)
    if not steps:
        raise ValueError("这次没排出能学的步骤。换个更具体的说法再试一次，比如：/路径 Redis 基础，三天学完")
    pid = f"lpv-{uuid.uuid4().hex[:8]}"
    payload = {
        "preview_id": pid, "goal": topic or goal[:40], "request": goal, "outcome": outcome,
        "target_id": target, "steps": steps, "dropped": dropped, "deadline": end.isoformat() if end else None,
        "days": days, "room": room, "inferred": [list(x) for x in inferred], "used_model": used_model, "status": "pending",
    }
    titles_now = {norm(s["title"]) for s in steps}
    old = next((t for t in active_paths(store) if _same_topic(
        payload["goal"], titles_now, t["goal"], {norm(s["title"]) for s in path_states(store, clock, t)})), None)
    payload["replaces"] = old["id"] if old else None
    superseded = []         # 同一主题的旧预览作废：两张都能点，就会存出两条一样的路径（D77 ⑩）
    for r in store.db.execute("SELECT value FROM kv WHERE key LIKE 'path_preview:%'").fetchall():
        q = json.loads(r["value"])
        if q.get("status") == "pending" and _same_topic(payload["goal"], titles_now, q["goal"],
                                                        {norm(s["title"]) for s in q["steps"] if isinstance(s, dict)}):
            q["status"] = "superseded"
            store.kv_set(f"path_preview:{q['preview_id']}", q)
            superseded.append(q["preview_id"])
    store.kv_set(f"path_preview:{pid}", payload)
    markdown = render_preview(store, clock, payload)

    value = {"kind": "path_preview", "preview_id": pid}
    yes = [button("确认，按期限安排", "primary", **value, action="accept"), button("只要路径，不设期限", **value, action="accept_plain")] \
        if end else [button("确认路径", "primary", **value, action="accept")]
    made = card(f"学习路径预览：{payload['goal']}", markdown, *yes, button("丢弃", **value, action="discard"))
    return {**payload, "markdown": markdown, "card": made, "superseded": superseded}


def _same_topic(goal_a: str, steps_a: set[str], goal_b: str, steps_b: set[str]) -> bool:
    """名字一样，或者较短的那份有一半以上的步骤重合（模型每次起的名字会有出入）。"""
    small = min(len(steps_a), len(steps_b))
    return norm(goal_a) == norm(goal_b) or (small > 1 and 2 * len(steps_a & steps_b) >= small)


def _close_replaced(store, clock, path_id: str | None) -> bool:
    """确认替换：关掉旧路径和包住它的学习目标。知识点和作答记录不动。"""
    old = get_task(store, path_id) if path_id else None
    if old is None or old["status"] != "active":
        return False
    for g in live_goals(store, "learning"):
        if g["constraints"].get("path_id") == old["id"]:
            set_status(store, clock, g["id"], "closed")
    set_status(store, clock, old["id"], "closed")
    return True


def _owner(store, spot_id: str) -> str:
    row = store.db.execute("SELECT n.owner FROM spots s JOIN notes n ON n.path = s.path WHERE s.id = ?",
                           (spot_id,)).fetchone()
    return row["owner"] if row else "agent"


def _step_line(i: int, s: dict, note: str = "") -> str:
    mark = "✓ " if s["ok"] else ""
    extra = "，有未解决的误解" if s["blocking"] else ""
    if s["last_review"] is None:
        state = "还没学" if placeholders.is_placeholder(s) else "还没练过"
    else:
        state = f"level {s['level']}，R {s['R']:.2f}{extra}" + ("，还没沉淀成笔记" if placeholders.is_placeholder(s) else "")
    name = s["title"] if placeholders.is_placeholder(s) else f"[[{s['title']}]]"
    return f"{i}. {mark}{name}（{state}）{note}"


def render_preview(store, clock, p: dict) -> str:
    new = sum(1 for s in p["steps"] if not s["id"])
    lines = [f"**主题**：{p['goal']}" + (f"，学到：{p['outcome']}" if p["outcome"] else "")]
    if p["deadline"]:
        end, days = date.fromisoformat(p["deadline"]), p["days"]
        per = -(-len(p["steps"]) // max(1, days))
        lines.append(f"**期限**：{end:%m-%d}" + ("（今天）" if days == 1 else f"（含今天 {days} 天）") + f"，每天约 {per} 步")
    elif p.get("room"):
        lines.append(f"**用时**：约 {p['room']} 天，想学的时候再开始，不设期限")
    if p.get("replaces"):
        lines.append(f"**注意**：你已经有一条同主题的路径（`{p['replaces']}`），确认后用这份替换它；包住它的学习目标一并关掉，作答记录保留")
    lines.append("**步骤**（按这个顺序学，✓ 是已经达标的）：")
    by_dst: dict[str, list[str]] = {}
    titles = {s["id"]: s["title"] for s in p["steps"] if s["id"]}
    for a, b, _ in p["inferred"]:
        by_dst.setdefault(b, []).append(titles.get(a, a))
    for i, s in enumerate(p["steps"], 1):
        focus = f"：{s['focus']}" if s["focus"] else ""
        if not s["id"]:
            lines.append(f"{i}. {s['title']}{focus}")
            continue
        st = spot_state(store, clock, s["id"])
        users = by_dst.get(s["id"], [])
        lines.append(_step_line(i, st) + focus + (f" ← 推断为「{'、'.join(users)}」的先修" if users else ""))
    lines.append("")          # 空一行收住列表，否则后面的说明会并进最后一步
    if p["dropped"]:
        lines.append("**没排进去**：" + "、".join(p["dropped"]))
    if new:
        lines.append(f"其中 {new} 步知识库里还没有笔记，确认后就能直接学、直接测；学会了再发 /沉淀 存成笔记。")
    if p["deadline"]:
        lines.append("“按期限安排”会同时建一个学习目标：把步骤分到每天，全部达标后做一道验收题。")
    human = sorted({titles.get(a, a) for a, _, _ in p["inferred"] if _owner(store, a) == "human"})
    if human:
        lines.append("「" + "、".join(human) + "」是你改过的笔记：推断的先修只作提议，不写入文件。")
    if p["inferred"]:
        lines.append("标“推断”的先修由模型给出，确认路径时一并写进对应 Spot 的 frontmatter `requires`。")
    return "\n".join(lines).strip()


def commit_path(vault_root: Path | None, store, clock, preview_id: str) -> dict:
    key = f"path_preview:{preview_id}"
    p = store.kv_get(key)
    if not p:
        raise ValueError(f"找不到学习路径预览 {preview_id}")
    if p.get("status") != "pending":
        return {"written": False, "reason": p.get("status")}
    ids, focus, new = [], {}, 0
    for s in p["steps"]:
        if isinstance(s, str):                     # D77 之前出的卡片：步骤只有 id
            s = {"id": s, "title": "", "focus": ""}
        sid = s["id"] if s["id"] and spot_state(store, clock, s["id"]) else None
        if sid is None:
            if not s["title"]:
                continue
            sid = placeholders.ensure(store, clock, s["title"])
        if sid in ids:
            continue
        ids.append(sid)
        new += placeholders.is_placeholder(spot_state(store, clock, sid))
        if s["focus"]:
            focus[sid] = s["focus"]
    if not ids:
        raise ValueError("这份预览里没有可学的步骤，重新规划一次：/路径 <想学的主题>")
    replaced = _close_replaced(store, clock, p.get("replaces"))
    task = create_task(store, clock, kind="path", goal=p["goal"], space="study", steps=ids,
                       constraints={"target_id": p["target_id"], "inferred": p["inferred"], "focus": focus,
                                    "request": p.get("request") or p["goal"], "outcome": p.get("outcome") or "",
                                    "dropped": p.get("dropped") or [], "days": p.get("room")},
                       status="active", expires_at=clock.time() + PATH_TTL_DAYS * 86400)
    written, proposed = 0, 0
    groups: dict[str, list[str]] = {}
    for a, b, t in p["inferred"]:
        row = store.db.execute("SELECT title FROM spots WHERE id = ?", (b,)).fetchone()
        groups.setdefault(a, []).append(row["title"] if row else t)
    for src, titles in groups.items():
        res = write_requires(vault_root, store, clock, src, titles) if vault_root else {"written": False}
        if res.get("written"):
            index_requires(store, clock, src, titles)
            written += len(titles)
        elif res.get("reason") != "unchanged":
            proposed += len(titles)
    p["status"] = "committed"
    p["task_id"] = task["id"]
    store.kv_set(key, p)
    nxt = next((s["title"] for s in path_states(store, clock, task) if not s["ok"]), None)
    return {"id": task["id"], "goal": p["goal"], "next": nxt, "steps": len(ids), "new": new, "written_edges": written,
            "proposed_edges": proposed, "deadline": p.get("deadline"), "days": p.get("days"), "room": p.get("room"),
            "replaced": p["replaces"] if replaced else None}


def describe_commit(res: dict) -> str:
    """确认之后告诉用户存了什么（命令、桌面端卡片、飞书共用）。goal / goal_error 由网关补。"""
    if not res.get("id"):
        done = {"committed": "已经确认过了", "discarded": "已经丢弃了",
                "superseded": "已经被后面同一主题的新预览取代了"}.get(res.get("reason"))
        return f"这份路径预览{done}。" if done else str(res.get("reason") or "这份路径预览已经处理过了。")
    parts = [f"已存为学习路径 `{res['id']}`：{res['goal']}（{res['steps']} 步）。"]
    if res.get("replaced"):
        parts.append(f"替换了原来的 `{res['replaced']}`。")
    if res.get("goal_id"):
        parts.append(f"同时建了学习目标 `{res['goal_id']}`，截止 {res['deadline']}，今天排了 {res['today']} 步。")
    elif res.get("goal_error"):
        parts.append(f"没有按期限建学习目标：{res['goal_error']}")
    if res["written_edges"]:
        parts.append(f"{res['written_edges']} 条推断的先修写进了 Spot 的 requires。")
    if res["proposed_edges"]:
        parts.append(f"{res['proposed_edges']} 条落在你改过的笔记上，只作提议、没有写入。")
    if res.get("room") and not res.get("deadline"):
        parts.append(f"没有设期限。想学的那天说一句“今天学完 {res['goal']}”，我再按那天排。")
    elif res.get("next"):
        parts.append(f"现在就可以开始：说“给我讲讲「{res['next']}」”，讲完发 `/测验 {res['next']}`。")
    return "".join(parts)


def discard_path(store, preview_id: str) -> bool:
    key = f"path_preview:{preview_id}"
    p = store.kv_get(key)
    if not p or p.get("status") != "pending":
        return False
    p["status"] = "discarded"
    store.kv_set(key, p)
    return True


def path_states(store, clock, task: dict) -> list[dict]:
    """路径进度在读取时现算（D66 ④）：每一步的掌握度、R 和误解都是当前值。已删除的 spot 跳过。"""
    return [s for s in (spot_state(store, clock, sid) for sid in task.get("steps") or []) if s]


def step_focus(store, spot_id: str) -> str:
    """进行中的路径里给这个知识点写的“学到什么”：占位知识点没有笔记，出题和判分参考它（D77 ⑧）。"""
    for t in active_paths(store):
        if text := ((t.get("constraints") or {}).get("focus") or {}).get(spot_id):
            return text
    return ""


def active_paths(store) -> list[dict]:
    return [t for t in list_tasks(store, statuses=("active",)) if t["kind"] == "path"]


def next_steps(store, clock) -> list[tuple[dict, dict]]:
    """每条进行中路径的第一个未达标步骤（给 D31 今日计划用）。"""
    out = []
    for t in active_paths(store):
        nxt = next((s for s in path_states(store, clock, t) if not s["ok"]), None)
        if nxt:
            out.append((t, nxt))
    return out


def find_path(store, text: str, *, exact: bool = False) -> dict | None:
    """名字或 id 完全一致的优先；再退到互相包含（空路径不参与，免得挡住同主题的新路径）。"""
    key, tasks = norm(text), active_paths(store)
    if not key:
        return None
    hit = next((t for t in tasks if key in (norm(t["goal"]), norm(t["id"]))), None)
    if hit or exact or len(key) < 2:
        return hit
    return next((t for t in tasks if t.get("steps") and (key in norm(t["goal"]) or norm(t["goal"]) in key)), None)


def progress(store, clock) -> list[dict]:
    """任务页：进行中的路径和每一步的状态，现算。"""
    out = []
    for t in active_paths(store):
        states = path_states(store, clock, t)
        out.append({"id": t["id"], "goal": t["goal"], "done": sum(1 for s in states if s["ok"]), "total": len(states),
                    "steps": [{"title": s["title"], "ok": bool(s["ok"]), "seen": s["last_review"] is not None, "level": int(s["level"] or 0),
                               "retention": round(float(s["R"]), 3)} for s in states]})
    return out


def format_paths(store, clock, task_id: str = "") -> str:
    if task_id:
        t = get_task(store, task_id)
        if not t or t["kind"] != "path":
            raise ValueError(f"找不到学习路径 {task_id}")
        tasks = [t]
    else:
        tasks = active_paths(store)
    if not tasks:
        return "没有进行中的学习路径。发 /路径 <目标> 规划一条（比如：/路径 RLHF）。"
    out = []
    for t in tasks:
        states = path_states(store, clock, t)
        done = sum(1 for s in states if s["ok"])
        out.append(f"**{t['goal']}**（`{t['id']}`，{done}/{len(states)} 步达标）")
        out += [_step_line(i, s) for i, s in enumerate(states, 1)]
        if not states:         # D77 之前存下的空路径
            out.append("这条路径没有步骤，重新规划一次：/路径 <想学的主题>；不要了发 /task close " + t["id"])
    return "\n".join(out)
