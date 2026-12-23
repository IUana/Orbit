"""agent 主导的 /测验（D67）。

为什么交给 agent：提示等级只有在来回交互里才有意义，用户没听懂题、要提示、想跳过，都需要自然语言理解。
代码守住会让分数变得不可信的几件事：
- 题型由代码按 spot 状态选定并锁在 active_quiz 里，agent 只写题面，判分时改不了（防止把简单题标成“应用”抬 level）；
- 提示次数由代码计（agent 给提示前必须调 quiz_hint）；
- quiz_grade 的 quote 必须是本题出题之后用户原话的片段（同 D64 的核对方式），对不上就退回；
- 结果 × 提示 × 题型 → grade / level 的换算是确定性的（mastery.grade_answer）。
判分由主 agent 当场做，不加后台调用（不变量 6）。
"""
import logging
from pathlib import Path

from .index import parse_frontmatter
from .mastery import QTYPE_LABEL, RESULTS, TARGET_R, grade_answer, record_mastery_event, retention, select_review_questions
from .misconceptions import add_misconception, after_answer, list_open, mark_explained, ready_to_verify, target_for_quiz
from .paths import find_path, match_spot, path_states, spot_lookup, step_focus
from .playbooks import check_verbatim, has_active_interview
from .prereqs import closure, norm, spot_state
from ..tasks import get_task

log = logging.getLogger("myagent.vault.quiz")

KEY = "active_quiz"
DEFAULT_ITEMS, TOPIC_ITEMS = 3, 5
QTYPE_GUIDE = {
    "recall": "复述题：请用户说出它的定义或核心要点。",
    "explain": "解释题：请用户用自己的话解释它的工作原理、为什么这样设计或局限在哪。",
    "apply": "应用题：给一个具体的项目或攻击 / 防御场景，请用户说明怎么用它、或者会出什么问题。",
    "transfer": "迁移题：换一个用户没见过的新场景（不要用之前讲过的例子），请用户判断它是否适用、怎么调整。",
}
HINT_GUIDE = {
    1: "第 1 级提示：只给思考方向（往哪方面想），不要透露答案的任何关键词。",
    2: "第 2 级提示：给出答案的一部分或关键线索，让用户补全剩下的。",
    3: "第 3 级提示：直接给出完整答案并解释。这道题按“看过答案”记，之后仍要调 quiz_grade 记录（result 按用户最后的表现填）。",
}


def has_active_quiz(store) -> bool:
    st = store.kv_get(KEY)
    return isinstance(st, dict) and st.get("mode") == "agent"


def _level_qtype(level: int, due: bool) -> str:
    """到期复习在当前 level 出题（level 0 也出复述），没到期的往上探一级。"""
    level = max(0, min(3, int(level or 0)))
    if due:
        return {0: "recall", 1: "recall", 2: "explain", 3: "apply"}[level]
    return {0: "recall", 1: "explain", 2: "apply", 3: "transfer"}[level]


def _item(store, clock, spot_id: str) -> dict | None:
    sp = spot_state(store, clock, spot_id)
    if sp is None:
        return None
    now = clock.time()
    m = target_for_quiz(store, spot_id, now)
    if m and m["status"] == "repairing":
        qtype = "transfer"                       # D68：满 24 小时的验证题必须是迁移题
    else:
        due = (sp["due"] is not None and float(sp["due"]) <= now) or sp["R"] <= TARGET_R
        qtype = _level_qtype(sp["level"], due)
    return {"spot_id": spot_id, "title": sp["title"], "qtype": qtype, "misconception_id": m["id"] if m else None,
            "status": "pending", "hints": 0, "asked_at": None, "result": None}


def select_items(store, clock, topic: str = "", *, vault_root: Path | None = None) -> tuple[str, list[dict]]:
    """返回（范围说明, 题目列表）。不带主题：先考到了验证时间的误解，再考到期复习（与晚间同一批），最多 3 题。
    带主题：先找进行中的学习路径，再找 spot，取它和 curated 先修里最薄弱的，最多 5 题。"""
    topic = " ".join(str(topic or "").split())
    now = clock.time()
    ids: list[str] = []
    if not topic:
        ids += [m["spot_id"] for m in list_open(store, ("repairing",)) if ready_to_verify(m, now)]
        ids += [q["spot_id"] for q in select_review_questions(store, clock, limit=DEFAULT_ITEMS)]
        scope, limit = "到期复习", DEFAULT_ITEMS
    else:
        limit = TOPIC_ITEMS
        from ..learning import acceptance_target, find_goal, goal_for_path, status as goal_status
        # 路径名现在是短主题（“Redis”），步骤名常常包含它（“Redis 数据结构”）：名字完全一致的知识点先于“互相包含”的路径
        path = find_path(store, topic, exact=True)
        goal = find_goal(store, topic, exact=True)
        exact_spot = None if path or goal else spot_lookup(store, vault_root).get(norm(topic))
        if not (path or goal or exact_spot):
            path = find_path(store, topic)
        goal = goal_for_path(store, path["id"]) if path else goal if goal or exact_spot else find_goal(store, topic)
        if goal and goal["status"] == "active" and goal_status(store, clock, goal)["path_ok"]:
            # D73 ⑬：路径都达标了 → 一道锁死为“迁移”的验收题，无提示答对才算通过
            target = acceptance_target(store, clock, goal)
            it = _item(store, clock, target) if target else None
            if it:
                it.update(qtype="transfer", goal_id=goal["id"], misconception_id=None)
                return f"学习目标「{goal['goal']}」验收", [it]
        if path is None and goal is not None:
            path = get_task(store, goal["constraints"].get("path_id") or "")
        if path:
            states = [s for s in path_states(store, clock, path) if not s["ok"]]
            ids = [s["id"] for s in states]
            scope = f"学习路径「{path['goal']}」"
        else:
            target = match_spot(store, topic, spot_lookup(store, vault_root))
            if target is None:
                raise ValueError(f"没找到和「{topic}」相关的 Spot 或学习路径。可以先 /沉淀 {topic}，或 /路径 {topic}。")
            states = [s for s in (spot_state(store, clock, x) for x in [target] + closure(store, target)) if s]
            states.sort(key=lambda s: (s["ok"], int(s["level"] or 0), s["R"]))
            ids = [s["id"] for s in states]
            scope = f"「{states[0]['title'] if states else topic}」及其先修"
    items: list[dict] = []
    for sid in dict.fromkeys(ids):
        it = _item(store, clock, sid)
        if it:
            items.append(it)
        if len(items) >= limit:
            break
    return scope, items


def quiz_guide(scope: str, n: int) -> str:
    """测验开始时给主 agent 的说明，落进会话日志（不变量 2）。"""
    return (
        f"【/测验 开始】范围：{scope}，共 {n} 题。\n"
        "做法：\n"
        "1. 先调用 quiz_next 拿第一题的概念和题型，按题型写一道具体的题。一次只问一题，不要在题面里给答案或暗示。\n"
        "2. 用户要提示或卡住求助时，先调用 quiz_hint，再按它返回的级别给提示；不调用就不要给提示。\n"
        "3. 用户没听懂题、反问时，解释题意或换个说法再问，这不算作答，不要判分。\n"
        "4. 用户作答后调用 quiz_grade：result 只能是 correct / partial / incorrect / skipped；quote 原样摘抄用户的作答"
        "（可以截取一段，不能改写），代码会核对。用户说不会 / 不知道 → incorrect，quote 摘那句话；用户说跳过 → skipped。"
        "只有用户说出了一个错误的论断（把错的当成对的，比如“KL 散度是对称的”）才填 misconception：一句话写出这个错误认识，quote 摘他说错的那句。答得不全、没答到要点、说的都对只是不够深，都不是误解，misconception 留空。\n"
        "5. 判分后简短反馈：答错或部分对要讲清正确的理解，有误解的要正面纠正；然后调用 quiz_next 出下一题。\n"
        "6. 用户说不考了，调用 quiz_cancel。所有题考完 quiz_next 会给出小结，照着告诉用户。"
    )


def begin(store, clock, topic: str = "", *, session_name: str = "", vault_root: Path | None = None) -> dict:
    if has_active_interview(store):
        raise ValueError("当前正在进行 /复盘 访谈，请先完成或发 /复盘 cancel 再开始测验。")
    scope, items = select_items(store, clock, topic, vault_root=vault_root)
    if not items:
        raise ValueError("现在没有到期要复习的 Spot。可以指定主题，比如：/测验 RLHF。")
    store.kv_set(KEY, {"mode": "agent", "topic": topic, "scope": scope, "items": items, "current": None,
                       "session": session_name, "started_at": clock.time(), "explained": []})
    return {"scope": scope, "n": len(items), "guide": quiz_guide(scope, len(items))}


def _state(store) -> dict:
    st = store.kv_get(KEY)
    if not (isinstance(st, dict) and st.get("mode") == "agent"):
        raise ValueError("当前没有进行中的测验。用户想测验时先调用 quiz_start。")
    return st


def _definition(store, spot_id: str, vault_root: Path | None) -> str:
    row = store.db.execute("SELECT path FROM spots WHERE id = ?", (spot_id,)).fetchone()
    if row and not row["path"]:                  # 占位知识点没有笔记：参考路径里写的“学到什么”（D77 ⑧）
        focus = step_focus(store, spot_id)
        return f"（还没有笔记）这一步要学到：{focus}" if focus else ""
    if not (vault_root and row):
        return ""
    fp = Path(vault_root) / row["path"]
    if not fp.is_file():
        return ""
    _, body = parse_frontmatter(fp.read_text(encoding="utf-8", errors="replace"))
    return " ".join(body.split())[:400]


def summary(st: dict) -> str:
    graded = [it for it in st["items"] if it["status"] == "graded"]
    if not graded:
        return "这次测验没有记录任何作答。"
    label = {"correct": "答对", "partial": "部分对", "incorrect": "答错"}
    parts = [f"「{it['title']}」{label.get(it['result'], it['result'])}" + (f"（提示 {it['hints']} 次）" if it["hints"] else "")
             for it in graded]
    return f"小结：{len(graded)} 题——" + "；".join(parts) + "。"


def next_item(store, clock, *, event_index: int, session_name: str = "", vault_root: Path | None = None) -> str:
    """出下一题：返回概念、题型、定义摘要（和误解）给 agent 写题面。event_index = 此刻会话事件数，
    用户的作答在它之后，quiz_grade 只在这之后的原话里核对 quote。"""
    st = _state(store)
    cur = st.get("current")
    if cur is not None and st["items"][cur]["status"] == "asked":
        it = st["items"][cur]
        return (f"上一题（{it['title']}）还没判分：用户作答后先调用 quiz_grade（用户说跳过就 result=skipped），再出下一题。")
    mark_explained(store, clock, st.get("explained"))       # D68：判出误解后 agent 已当场讲解
    st["explained"] = []
    idx = next((i for i, it in enumerate(st["items"]) if it["status"] == "pending"), None)
    if idx is None:
        text = summary(st)
        store.kv_set(KEY, None)
        return f"所有题都考完了，测验结束。{text}请把小结告诉用户，并简短说一下接下来该复习什么。"
    it = st["items"][idx]
    it.update(status="asked", asked_at=int(event_index), session=session_name)
    st["current"] = idx
    store.kv_set(KEY, st)
    lines = [f"第 {idx + 1}/{len(st['items'])} 题：概念「{it['title']}」，题型：{QTYPE_LABEL[it['qtype']]}。",
             QTYPE_GUIDE[it["qtype"]]]
    if it["misconception_id"]:
        from .misconceptions import get
        m = get(store, it["misconception_id"])
        if m:
            what = {"suspected": "需要确认用户是否真的这样认为", "active": "用户之前答错时暴露的",
                    "repairing": "已经纠正过、现在验证是否真的改过来了"}.get(m["status"], "")
            lines.append(f"这道题要针对一个误解（{what}）：用户曾认为“{m['text']}”。题目要能区分对错理解，但不要在题面里提到这个误解。")
    if it.get("goal_id"):
        lines.append("这是学习目标的验收题：换一个用户没见过的新情境（不要用之前讲过或笔记里的例子）。"
                     "用户要提示就照常先调 quiz_hint 再给，但给了提示这题就不算验收通过，可以如实告诉用户。")
    d = _definition(store, it["spot_id"], vault_root)
    if d:
        lines.append(f"Spot 笔记摘要（出题和判分参考，不要直接念给用户）：{d}")
    return "\n".join(lines)


def hint(store) -> str:
    st = _state(store)
    cur = st.get("current")
    if cur is None or st["items"][cur]["status"] != "asked":
        raise ValueError("现在没有待作答的题目，不需要提示。")
    it = st["items"][cur]
    if it["hints"] >= 3:
        return "已经给过完整答案了，不能再提示。请等用户作答后调用 quiz_grade。"
    it["hints"] += 1
    store.kv_set(KEY, st)
    return HINT_GUIDE[it["hints"]]


def grade(store, clock, *, result: str, quote: str = "", misconception: str = "", user_turns: list[str]) -> str:
    """判分：核对原话 → 换算 → 写掌握度事件 → 推进误解状态。user_turns = 本题出题之后用户的原话。"""
    st = _state(store)
    cur = st.get("current")
    if cur is None or st["items"][cur]["status"] != "asked":
        raise ValueError("现在没有待判分的题目：先调用 quiz_next 出题。")
    if result not in RESULTS:
        raise ValueError("result 只能是 correct / partial / incorrect / skipped。")
    it = st["items"][cur]
    quote, misconception = str(quote or "").strip(), " ".join(str(misconception or "").split())
    if result != "skipped":
        if not quote:
            raise ValueError("要附上用户作答的原话（quote）。用户还没作答的话，先等用户回答。")
        if check_verbatim({"q": [quote]}, user_turns):
            raise ValueError(f"「{quote[:60]}」不是用户在这道题出题之后说的原话（核对时已忽略空白和标点）。"
                             "请原样摘抄用户的作答（可以截取一段）；用户还没作答就先等。")
    if misconception and result not in ("incorrect", "partial"):
        misconception = ""                       # 答对了就谈不上误解
    conv = grade_answer(result, it["hints"], it["qtype"])
    feedback = []
    if conv:
        g, lvl, drop = conv
        res = record_mastery_event(store, clock, spot_id=it["spot_id"], kind="review", grade=g, level_evidence=lvl,
                                   quote=quote, source=f"quiz:{st.get('session', '')}", qtype=it["qtype"],
                                   hint_level=it["hints"], result=result, drop_to=drop)
        feedback.append(f"已记录：{QTYPE_LABEL[it['qtype']]}题 {result}，提示 {it['hints']} 次 → level {res['level']}，"
                        f"半衰期 {res['half_life_days']:.1f} 天。")
    else:
        feedback.append("已跳过这道题，不改变掌握度。")
    # D68：针对某条误解出的题，推进那一条；agent 另外描述的误解视为同一条，不重复登记
    m = None
    if it["misconception_id"]:
        m = after_answer(store, clock, it["misconception_id"], result=result, hint_level=it["hints"],
                         qtype=it["qtype"], new_misconception=bool(misconception))
        if m:
            feedback.append({"dismissed": "之前怀疑的误解已排除。", "active": "误解确认存在。",
                             "repairing": "误解进入“已纠正、待隔天验证”。", "resolved": "这个误解已经验证改正了。"}
                            .get(m["status"], ""))
    elif misconception:
        m = add_misconception(store, clock, spot_id=it["spot_id"], text=misconception, quote=quote, source="quiz")
        if m:
            feedback.append("记下了一条误解。")
    if m and m["status"] == "active":
        st["explained"].append(m["id"])          # 下一次 quiz_next 时推到 repairing
        feedback.append("请现在正面纠正这个误解，讲清正确的理解。")
    elif result in ("incorrect", "partial"):
        feedback.append("请简短讲清正确的理解。")
    if it.get("goal_id"):          # D73 ⑬：验收题的结果交给学习目标判定
        from ..learning import record_acceptance
        feedback.append(record_acceptance(store, clock, it["goal_id"], result=result, hints=it["hints"]))
    it.update(status="graded" if conv else "skipped", result=result)
    st["current"] = None
    store.kv_set(KEY, st)
    feedback.append("然后调用 quiz_next 出下一题。")
    return " ".join(f for f in feedback if f)


def cancel(store) -> str:
    st = store.kv_get(KEY)
    if not (isinstance(st, dict) and st.get("mode") == "agent"):
        return "当前没有进行中的测验。"
    store.kv_set(KEY, None)
    return "测验已结束。" + summary(st)


def evening_entry(store, clock, due_spots: list[dict]) -> str | None:
    """晚间消息里的复习入口（D67 ⑥ / D68 ④）：只列标题，不贴题；误解只报数量。"""
    now = clock.time()
    suspected = len(list_open(store, ("suspected",)))
    verify = sum(1 for m in list_open(store, ("repairing",)) if ready_to_verify(m, now))
    if not due_spots and not suspected and not verify:
        return None
    lines = ["**🧠 今日复习**"]
    if due_spots:
        lines.append("到期：" + "、".join(f"「{sp['title']}」" for sp in due_spots))
    extra = []
    if suspected:
        extra.append(f"{suspected} 条误解待确认")
    if verify:
        extra.append(f"{verify} 条误解待验证")
    if extra:
        lines.append("另有 " + "、".join(extra) + "。")
    lines.append("回复“开始复习”或发 `/测验`，我一题一题地问，可以要提示、可以跳过。")
    return "\n".join(lines)
