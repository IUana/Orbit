"""决定卡和文字版：把 compare.py 算出来的选择写成给人看的几行，以及给主模型的那一份（没有日历标题和邮件内容）。"""
from datetime import datetime

from ...personal.cards import button, card
from . import todo
from .compare import day_label, hm, num_text
from .intake import LOCAL, Ask


def ask_of(inv: dict) -> Ask:
    """算的时候实际用的那一份（带假设）；还没算过就是用户说了的那些。"""
    return Ask.load(inv["data"].get("eff") or inv["data"]["ask"])


def headline(inv: dict) -> str:
    """主模型也看得到这一行，所以只有名字、日子和城市；地点和事由（可能出自朋友的原文）只写在卡片正文里。"""
    ask = ask_of(inv)
    return " · ".join(x for x in (ask.who or "朋友", day_label(ask.day) if ask.day else "日子没定", "本地" if ask.city == LOCAL else ask.city) if x)


def _stay(o: dict) -> str:
    a, b = o["leave"], o["home"]
    back = f"{int(b[5:7])} 月 {int(b[8:10])} 日 {b[11:16]}" if b[:10] != o["day"] else b[11:16]
    about = "" if o.get("exact") else "约 "            # 只有查到了去程和回程的真车次，才说得准
    return f"{about}{a[11:16]} 出门，{about}{back} 到家"


def whom(inv: dict) -> str:
    """“小林（杭州）”。会进会话，所以只有名字和城市。"""
    city = ask_of(inv).city
    return (inv["who"] or "朋友") + ("" if city == LOCAL else f"（{city}）")


def leave(inv: dict) -> datetime:
    return datetime.fromisoformat(inv["data"]["picked"]["leave"])


def leaving(inv: dict) -> str:
    p, t = inv["data"]["picked"], leave(inv)
    day = "" if t.date().isoformat() == p["day"] else "前一天 "
    return f"{'' if p.get('exact') else '约 '}{day}{t:%H:%M} 出门"


def assumptions(ask: Ask) -> list[str]:
    value = {"day": lambda: day_label(ask.day), "start": lambda: f"{hm(ask.start)} 见", "hours": lambda: f"待 {num_text(ask.hours)} 小时",
             "city": lambda: "在本地" if ask.city == LOCAL else ask.city, "nights": lambda: f"住 {ask.nights} 晚"}
    return [f"{value[k]()}（{why}）" for k, why in ask.assumed.items() if k in value]


def body(inv: dict) -> str:
    d = inv["data"]
    ask = ask_of(inv)
    what = "，".join(x for x in (ask.place, ask.matter) if x)
    lines = [f"**说的是**：{what}"] if what else []
    lines.append(f"**路上**：{d['way']['text']}")
    if guessed := assumptions(ask):
        lines.append(f"**假设**：{'；'.join(guessed)}。不对就直接说一声，或者发 `/邀约 {inv['id']} 改 下午 2 点，待 3 小时`")
    if d["calendar"] != "ok":
        lines.append("⚠️ " + ("没有接日历，只对照了目标、任务和提醒" if d["calendar"] == "none" else f"日历没读到（{d['calendar']}），这次没有核对日程"))
    if d.get("injection"):
        lines.append("⚠️ 原文里夹着写给 AI 的指令，没有理会")
    for i, o in enumerate(d["options"], 1):
        lines += ["", f"**{i}. {o['label']}**" + (f"（{_stay(o)}）" if o.get("leave") else "")]
        lines += [f"- {x['text']}（{x['basis']}）" for x in o["impacts"]] or ["- 原来的安排都不用动" if o["key"] == "decline" else "- 没有撞到已有安排"]
    n = next(i for i, o in enumerate(d["options"], 1) if o["key"] == inv["rec"])
    return "\n".join([*lines, "", f"**建议选 {n}**：{d['why']}。"])


def make_card(inv: dict) -> tuple[dict, str]:
    """→ (卡片, 文字版)。带 rev：重算过以后，旧卡片上的按钮不再算数。"""
    title, text = f"邀约：{headline(inv)}", body(inv)
    buttons = [button(o["label"], "primary" if o["key"] == inv["rec"] else "default", kind="invite", invite_id=inv["id"], rev=inv["rev"], action=o["key"])
               for o in inv["data"]["options"]]
    return card(title, text, *buttons), f"**{title}**\n\n{text}\n\n选哪个：发 `/邀约 {inv['id']} 选 1`（或 2、3）"


def for_model(inv: dict, shown: bool) -> str:
    d = inv["data"]
    ask = ask_of(inv)
    out = [f"邀约 #{inv['id']}：{headline(inv)}，{day_label(ask.day)} 是 {ask.day.isoformat()}", f"路上：{d['way']['text']}"]
    if guessed := assumptions(ask):
        out.append("假设（用户没说）：" + "；".join(guessed))
    for i, o in enumerate(d["options"], 1):
        cost = "；".join(x["model"] for x in o["impacts"]) or ("原来的安排不用动" if o["key"] == "decline" else "没有撞到已有安排")
        out.append(f"{i}. {o['label']}" + (f"（{_stay(o)}）" if o.get("leave") else "") + f"：{cost}")
    n = next(i for i, o in enumerate(d["options"], 1) if o["key"] == inv["rec"])
    out.append(f"建议选 {n}：{d['why_model']}。建议是按固定规则算的，照实说，不要改成别的。")
    out.append(("完整的卡片会跟在你这条回复后面，用户在上面点选；几点、待多久不对，用户直接说一声就重算，卡片上改不了。" if shown else f"卡片没发出去，让用户发 `/邀约 {inv['id']}` 看完整的。")
               + "回复用两三句话说清撞上什么、建议哪个、有哪些是假设，不要逐条重复；不要替用户选，也不要说已经回复了对方。"
               "日历里的安排你只看得到时间，别猜是什么事。")
    return "\n".join(out)


def questions(inv: dict, missing: list[str]) -> list[str]:
    ask = ask_of(inv)
    who = ask.who or "对方"
    text = {"day": "是哪一天", "city": f"{who}的学校在哪个城市" if "学校" in ask.place else "在哪个城市见",
            "home": "你平时在哪个城市（说一声“常住城市改成上海”，以后不再问）"}
    return [text[k] for k in missing]


def row(inv: dict, trip: str) -> dict:
    """任务页里的一行。给用户自己看，要处理的安排带日历标题。trip：行程到哪一步了，不用排就是空的。"""
    d, stage = inv["data"], inv["stage"]
    p = d.get("picked") or {}
    if stage == "asking":
        note = "还差：" + "；".join(questions(inv, ask_of(inv).missing() or ["home"]))
    elif stage == "deciding":
        note = "建议：" + next((o["label"] for o in d["options"] if o["key"] == inv["rec"]), "")
    else:
        note = "，".join(x for x in (f"{hm(p['start'])} 见" if p.get("day") else "", f"行程{trip}" if trip else "") if x)
    return {"id": inv["id"], "title": headline(inv), "stage": stage, "label": inv["label"], "note": note,
            "todos": [{"n": n, "text": t["text"], "state": todo.state(t), "open": todo.is_open(t), "undecided": t["acts"] is None}
                      for n, t in enumerate(d.get("todos") or [], 1)] if stage == "settled" else []}


def score(rows: list[dict]) -> str:
    """/邀约 成绩：打断了几次、漏了几处、有几次没按建议选。只算选过的。"""
    if not rows:
        return "还没有选过的邀约，用几次再来看。"
    asks = [x["data"].get("asks", 1) for x in rows]
    missed = sum(len(x["data"].get("missed") or []) for x in rows)
    extra = sum(x["asked"] for x in rows)
    changed = [x for x in rows if x["chosen"] != x["rec"]]
    name = lambda x, key: next((o["label"] for o in x["data"]["options"] if o["key"] == key), key)       # noqa: E731
    lines = [f"选过的邀约 {len(rows)} 条：",
             f"- 要你拿主意：平均每条 {num_text(sum(asks) / len(asks))} 次，最多 {max(asks)} 次（目标不超过 2 次）；另外补信息一共问了 {extra} 次",
             f"- 漏掉的冲突：{missed} 处（目标 0，按你发过的 `/邀约 <编号> 漏了 …` 算）",
             f"- 没按建议选：{len(changed)} 次"]
    return "\n".join(lines + [f"  - #{x['id']} {headline(x)}：建议“{name(x, x['rec'])}”，你选了“{name(x, x['chosen'])}”" for x in changed])


def listing(invs: list[dict]) -> str:
    return "\n".join(f"- #{x['id']} {headline(x)} · {x['label']}" for x in invs)


