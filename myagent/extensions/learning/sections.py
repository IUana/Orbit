"""学习在早晚报、首页摘要和顺带建议里的那几段。全部由代码算，不调模型。"""
from ...personal.ext import Section
from ...personal.goals import live_goals
from ...personal.review_filter import filter_reviewable
from ...personal.rules import allowed
from . import goal, questions
from .mastery import TARGET_R, retention, select_review_questions
from .paths import next_steps, on_hold
from .placeholders import PRACTISED
from .quiz import evening_entry
from .spots import list_spot_candidates

MIN_TITLE = 2          # 太短的标题在一句话里到处都能撞上，不拿来触发建议


def plan(store, clock) -> list[dict]:
    """今天可以做的学习的事：目标今天该推进的步骤 → 到期复习 → 学习路径的下一步 → 搁置的疑问。

    白名单准入原则（D24）：每日复习只从用户确认沉淀的 spots 表挑选，候选概念不算。
    """
    now = clock.time()
    # 学习目标（D73 ⑭）有截止日，排在到期复习之前。目标里还没轮到的步骤（排在以后几天的）不当作“到期复习”提前塞进来，
    # 否则分摊就失效了：没复习过的 spot R=0，天天算到期
    items, covered, scheduled = goal.plan_items(store, clock)
    out = list(items)

    due = []
    for sp in allowed(store, "review", filter_reviewable([dict(r) for r in store.db.execute(f"SELECT * FROM spots WHERE {PRACTISED}") if r["id"] not in scheduled])):
        r_now = retention(sp["half_life_days"], sp["last_review"], now)
        if (sp["due"] is not None and float(sp["due"]) <= now) or r_now <= 0.7:
            due.append(((float(sp.get("importance") or 1.0) + 1.0) * (1.0 - r_now), r_now, sp))
    due.sort(key=lambda x: x[0], reverse=True)
    out += [{"kind": "review_spot", "title": f"复习概念：{sp['title']}", "detail": f"level={sp['level']}，记忆保留率 R≈{r_now:.2f}",
             "ref_id": sp["id"]} for _, r_now, sp in due[:3]]

    # 学习路径的下一步（D66 ⑤）：已经列过的 spot 不重复；被学习目标包住的路径由目标排
    listed = {c["ref_id"] for c in out if c["kind"] in ("review_spot", "goal_step")}
    for task, step in next_steps(store, clock):
        if step["id"] in listed or task["id"] in covered:
            continue
        out.append({"kind": "path_step", "title": f"学习路径「{task['goal'][:40]}」下一步：{step['title']}",
                    "detail": "还没学过：先让我讲一遍，再出题" if step["last_review"] is None else
                              f"level={step['level']}，R≈{step['R']:.2f}" + ("，有未解决的误解" if step["blocking"] else ""),
                    "ref_id": step["id"], "of": f"task:{task['id']}", "later": on_hold(store, clock, task)})

    return out + [{"kind": "shelved_question", "title": f"处理搁置疑问：{q['text'][:60]}",
                   "detail": f"已搁置 {q['days']} 天，弄懂了或不想管了就说一声", "ref_id": q["id"]} for q in questions.list_shelved_questions(store, clock)[:3]]


def evening(store, clock) -> list[tuple[int, object]]:
    """[(排在哪, 这一段)]。"""
    def reviews():       # D67 ⑥：不贴模板题，给 /测验 的入口；D68 ④：误解只报数量
        due = select_review_questions(store, clock, limit=3)
        text = evening_entry(store, clock, due)
        return text and text + ("\n（某个概念不需要复习，发 `/沉淀 rm 概念名` 永久移除）" if due else "")

    def candidates():
        names = list_spot_candidates(store)[:3]
        return names and ("**💡 可沉淀的候选概念（确认后才会进入复习池）**\n"
                          f"- {' · '.join(f'`{c}`' for c in names)}\n"
                          "发 `/沉淀 概念名` 纳入复习池，或 `/沉淀 rm 概念名` 永久忽略。")

    def shelved():
        rows = questions.list_shelved_questions(store, clock)[:3]
        return rows and Section(questions.evening_text(rows), questions.evening_buttons(rows))

    # D73 ⑭：学习目标每天的量超过上限 / 过了截止日，问延期、缩范围还是加量
    return [(30, reviews), (32, candidates), (34, shelved), (50, lambda: goal.evening_section(store, clock))]


def home(store, clock) -> list[dict]:
    out = []
    for g in live_goals(store, "learning"):
        if g["status"] == "paused":
            continue
        st = goal.status(store, clock, g)
        left = st["total"] - st["done"]
        if st["overdue"]:
            text = f"「{g['goal']}」过了截止日，还差 {left} 步"
        elif left:
            text = f"「{g['goal']}」还差 {left} 步，剩 {st['days_left']} 天"
        else:
            text = f"「{g['goal']}」每一步都达标了，差一道验收题"
        out.append({"space": "study", "icon": "target", "text": text, "page": "goals"})
    due = len(allowed(store, "review", store.db.execute(f"SELECT title FROM spots WHERE {PRACTISED} AND due IS NOT NULL AND due <= ?", (clock.time(),)).fetchall()))
    if due:
        out.append({"space": "study", "icon": "book", "text": f"{due} 个知识点该复习了", "page": "profile", "tab": "study"})
    return out


def suggest(store, clock, turn: dict) -> list[dict]:
    """用户刚提到一个快忘了的知识点 → 测一题；提到候选收件箱里的概念 → 沉淀。在说生活的事就不插学习建议（D79）。"""
    if turn["lead"] == "life":
        return []
    now, low, out = clock.time(), turn["text"].lower(), []
    rows = store.db.execute(f"SELECT id, title, half_life_days, last_review, due FROM spots WHERE {PRACTISED} ORDER BY importance DESC").fetchall()
    for r in allowed(store, "review", rows):
        title = str(r["title"] or "").strip()
        if len(title) < MIN_TITLE or title.lower() not in low:
            continue
        r_now = retention(r["half_life_days"] or 1.0, r["last_review"], now)
        due = bool(r["due"] and r["due"] <= now)
        if due or r_now < TARGET_R:
            why = "已经到复习时间了" if due else f"记忆保持率估计只剩 {r_now:.0%}"
            out.append({"key": f"quiz:{r['id']}", "text": f"你提到了「{title}」，{why}。要不要测一题，看看还记得多少？",
                        "command": f"/测验 {title}", "accept": "测一题"})
    return out + [{"key": f"spot:{name.lower()}", "text": f"「{name}」最近聊到好几次，要不要沉淀成一张知识卡，以后好复习？",
                   "command": f"/沉淀 {name}", "accept": "沉淀"}
                  for name in list_spot_candidates(store) if len(name) >= MIN_TITLE and name.lower() in low]
