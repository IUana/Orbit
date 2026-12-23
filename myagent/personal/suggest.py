"""顺带建议（D70 ⑧）：新用户不知道有 /复盘 /测验 /沉淀，也不会养成习惯，就在合适的时候问一句。

时机全由代码判断，不调模型（不变量 6：回复路径上不加模型调用）：
- 复盘：这一轮刚把一个行程或学习路径标成完成（task_update done）；
- 测验：用户原话提到了一个已有的知识点，而它快忘了（R < 0.7）或已经到期；
- 沉淀：用户原话提到了候选概念收件箱里、还没沉淀成知识卡的概念。
建议跟在这一轮回复后面，以一张带按钮的卡片出现，不是系统主动发起的消息，不占早晚报配额（不变量 5）。
节流：每轮最多一条、每天最多 DAILY_CAP 条、同一件事 COOLDOWN 内不重复；点“不用”就 SNOOZE 内不再提。
有测验或复盘访谈正在进行时不打断。
"""
import json

from .vault.mastery import TARGET_R, retention

KV = "suggestions"
DAILY_CAP = 2
COOLDOWN = 3 * 86400
SNOOZE = 7 * 86400
MIN_TITLE = 2
ALLOWED_PREFIXES = ("/复盘 ", "/测验 ", "/沉淀 ")   # 卡片按钮能触发的命令只有这三种


def _state(store) -> dict:
    s = store.kv_get(KV) or {}
    return {"last": dict(s.get("last") or {}), "snooze": dict(s.get("snooze") or {}), "days": dict(s.get("days") or {})}


def _blocked(state: dict, key: str, now: float) -> bool:
    return now - float(state["last"].get(key, 0)) < COOLDOWN or now < float(state["snooze"].get(key, 0))


def _done_tasks(new_events) -> list[str]:
    ids = []
    for e in new_events:
        msg = e.get("message") or {}
        for c in msg.get("tool_calls") or []:
            fn = c.get("function") or {}
            if fn.get("name") != "task_update":
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                continue
            if args.get("action") == "done" and args.get("task_id"):
                ids.append(str(args["task_id"]))
    return ids


def pick(store, clock, *, text: str, new_events, lead: str | None = None, modules=None) -> dict | None:
    """这一轮该不该顺带建议，建议什么。返回 {key, text, command, accept} 或 None。"""
    if modules is not None and "learning" not in modules:
        return None
    if store.kv_get("active_quiz") or store.kv_get("active_interview"):
        return None
    now, today = clock.time(), clock.now().strftime("%Y-%m-%d")
    state = _state(store)
    if int(state["days"].get(today, 0)) >= DAILY_CAP:
        return None
    for task_id in _done_tasks(new_events):
        row = store.db.execute("SELECT goal, kind FROM tasks WHERE id = ? AND status = 'done'", (task_id,)).fetchone()
        key = f"review:{task_id}"
        if row and not _blocked(state, key, now):
            what = "这次行程" if row["kind"] == "trip" else "这条学习路径"
            return {"key": key, "text": f"「{row['goal']}」完成了。要不要花几分钟复盘{what}，把做对的、踩过的坑记下来？",
                    "command": f"/复盘 {row['goal']}", "accept": "复盘一下"}
    if lead == "life":          # 在说生活的事，不插学习建议（D79）
        return None
    low = (text or "").lower()
    for r in store.db.execute("SELECT id, title, half_life_days, last_review, due FROM spots"
                              " WHERE path IS NOT NULL OR last_review IS NOT NULL ORDER BY importance DESC"):
        title = str(r["title"] or "").strip()
        if len(title) < MIN_TITLE or title.lower() not in low:
            continue
        r_now = retention(r["half_life_days"] or 1.0, r["last_review"], now)
        due = bool(r["due"] and r["due"] <= now)
        key = f"quiz:{r['id']}"
        if (due or r_now < TARGET_R) and not _blocked(state, key, now):
            why = "已经到复习时间了" if due else f"记忆保持率估计只剩 {r_now:.0%}"
            return {"key": key, "text": f"你提到了「{title}」，{why}。要不要测一题，看看还记得多少？",
                    "command": f"/测验 {title}", "accept": "测一题"}
    from .vault.spots import list_spot_candidates
    for name in list_spot_candidates(store):
        key = f"spot:{name.lower()}"
        if len(name) >= MIN_TITLE and name.lower() in low and not _blocked(state, key, now):
            return {"key": key, "text": f"「{name}」最近聊到好几次，要不要沉淀成一张知识卡，以后好复习？",
                    "command": f"/沉淀 {name}", "accept": "沉淀"}
    return None


def mark_shown(store, clock, key: str):
    state = _state(store)
    today = clock.now().strftime("%Y-%m-%d")
    state["last"][key] = clock.time()
    state["days"] = {today: int(state["days"].get(today, 0)) + 1}       # 只留今天的计数
    store.kv_set(KV, state)


def snooze(store, clock, key: str):
    state = _state(store)
    state["snooze"][key] = clock.time() + SNOOZE
    store.kv_set(KV, state)


def card(s: dict, channel: str) -> dict:
    """飞书卡片格式（本机渠道会把它转成 card 消息，按钮 value 只留在网关这边，D64）。"""
    def button(label, action, kind="default"):
        return {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": kind,
                "value": {"kind": "suggestion", "action": action, "key": s["key"], "command": s["command"],
                          "channel": channel}}
    return {"config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": "顺带一提"}},
            "elements": [{"tag": "markdown", "content": s["text"]},
                         {"tag": "action", "actions": [button(s["accept"], "accept", "primary"),
                                                       button("这几天不用", "dismiss")]}]}
