"""拟给别人的话：回邀约的、跟原来的安排打招呼的。都是固定模板，不调模型；Orbit 不发，用户自己复制。

默认不写具体原因：只说“走不开”。原因单独告诉用户，用户要写才写进去；别的邀约是谁约的，任何时候都不写。
"""
from datetime import date

from .compare import HARD, day_label


def _clock(minutes: float) -> str:
    """说话时的钟点：上午 10 点、下午 2 点半。"""
    h, m = divmod(int(minutes) % (24 * 60), 60)
    part = "早上" if h < 9 else "上午" if h < 12 else "中午" if h == 12 else "下午" if h < 18 else "晚上"
    return f"{part} {h if h <= 12 else h - 12} 点" + {0: "", 30: "半"}.get(m, f" {m} 分")


def blocker(inv: dict) -> dict | None:
    """原来那个时间为什么不行：撞得最狠的那一条。答应原样去的没有。"""
    opts, picked = inv["data"].get("options") or [], inv["data"].get("picked") or {}
    if not opts or picked.get("key") == "go":
        return None
    return next((x for x in opts[0]["impacts"] if x["level"] == HARD), None)


def _why(x: dict) -> str:
    """写给对方看的原因。"""
    return {"event": f"我有「{x['title']}」" if x.get("title") else "我有安排", "goal": "我最近在赶一个学习计划", "deadline": "有个截止日要赶",
            "trip": "我那几天在外地", "invite": "我那天先约了别人"}.get(x["kind"], "时间来不及")


def draft(inv: dict, *, why: bool = False) -> str:
    """回邀约的话。按用户选的那种来，钟点是假设的就用商量的口气。"""
    d = inv["data"]
    ask, picked = d["eff"], d["picked"]
    old = day_label(date.fromisoformat(ask["day"]))
    x = blocker(inv)
    busy = _why(x) if why and x else ""
    if picked["key"] == "decline":
        return f"谢谢你叫我！不过 {old}{busy or '我走不开'}，这次去不了，下次再约。"
    new, start = day_label(date.fromisoformat(picked["day"])), _clock(picked["start"])
    if picked["key"] == "move":
        return f"{old}{busy or '我走不开'}，改到 {new} 行吗？{start}左右见。"
    if picked["key"] == "shift":
        return f"{old} 可以，不过{busy or '那天我还有点别的事'}。能不能{start}见，待到{_clock(picked['start'] + picked['hours'] * 60)}左右？"
    stay = f"，住 {picked['nights']} 晚" if picked["nights"] else ""
    if "start" in ask.get("assumed", {}):
        return f"好呀，{new} 见{stay}！我大概{start}到，你方便吗？"
    return f"好呀，{new} {start}见{stay}！"


def notice(item: dict, field: str = "text") -> str:
    """跟原来的安排打招呼。field：text 给用户，带日历标题；model 给主模型，只有时间。"""
    if item["kind"] == "invite":
        return "不好意思，那天临时有别的事，这次去不了了，改天再约行吗？"
    if item["kind"] == "trip":
        return "不好意思，这次出行我这边有变动，去不了了，先跟你说一声。"
    return f"不好意思，{item[field]}我临时有事来不了，先跟你说一声。要是需要改时间或者补什么，你告诉我。"
