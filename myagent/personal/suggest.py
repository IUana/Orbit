"""顺带建议（D70 ⑧）：新用户不知道有 /复盘 /测验 /沉淀，也不会养成习惯，就在合适的时候问一句。

时机全由代码判断，不调模型（不变量 6：回复路径上不加模型调用）。有哪些建议由扩展交（事件 suggest，D83），这里管节流和卡片。
建议跟在这一轮回复后面，以一张带按钮的卡片出现，不是系统主动发起的消息，不占早晚报配额（不变量 5）。
节流：每轮最多一条、每天最多 DAILY_CAP 条、同一件事 COOLDOWN 内不重复；点“不用”就 SNOOZE 内不再提。
有测验或复盘访谈这类引导式活动正在进行时不打断。
"""
from . import cards

KV = "suggestions"
DAILY_CAP = 2
COOLDOWN = 3 * 86400
SNOOZE = 7 * 86400


def _state(store) -> dict:
    s = store.kv_get(KV) or {}
    return {"last": dict(s.get("last") or {}), "snooze": dict(s.get("snooze") or {}), "days": dict(s.get("days") or {})}


def _blocked(state: dict, key: str, now: float) -> bool:
    return now - float(state["last"].get(key, 0)) < COOLDOWN or now < float(state["snooze"].get(key, 0))


def pick(host, store, clock, *, text: str, new_events, lead: str | None = None) -> dict | None:
    """这一轮该不该顺带建议，建议什么。返回 {key, text, command, accept} 或 None。host：扩展宿主（gateway.ext）。"""
    if host.collect("occupied"):
        return None
    now, today = clock.time(), clock.now().strftime("%Y-%m-%d")
    state = _state(store)
    if int(state["days"].get(today, 0)) >= DAILY_CAP:
        return None
    turn = {"text": text or "", "events": new_events, "lead": lead}
    return next((s for s in host.flat("suggest", turn) if not _blocked(state, s["key"], now)), None)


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
    value = {"kind": "suggestion", "key": s["key"], "command": s["command"], "channel": channel}
    return cards.card("顺带一提", s["text"], cards.button(s["accept"], "primary", **value, action="accept"),
                      cards.button("这几天不用", **value, action="dismiss"))
