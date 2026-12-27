"""答应去以后，撞上的原有安排逐件处理：要通知、要退票，还是不用管。退票费什么时候涨也在这里算。

全是代码算的，不调模型。只处理要跟别人交代的（日历里的事、别的行程、别的邀约）；目标和截止日的影响决定卡上说过了，没有人要通知。
每件事有两种说法：text 给用户，带日历标题；model 给主模型和会进会话的地方，只有时间。
"""
from datetime import date, datetime, timedelta

from .compare import HARD, day_label

NOTIFY, REFUND, IGNORE, DONE = "通知", "退票", "不用管", "办完了"
KINDS = ("event", "trip", "invite")
# 12306 官网“退票常见问题”的规则，2026-12-27 核对。原文没说正好 48 / 24 小时算哪边，所以一律写成“之前”，宁可说早
RULES = ((8 * 24, 0), (48, 5), (24, 10))       # (开车前多少小时之前, 收票价的百分之几)
LAST, ONLINE = 20, 25                          # 24 小时以内收 20%；网上退票截止到开车前 25 分钟
CHECKED = "2026-12-27"


def key_of(kind: str, ref, title: str) -> str:
    return f"{kind}:{ref}:{title[:30]}"


def said(text: str) -> dict:
    """用户说漏了的一件：不在日历上，原话只给用户自己看。"""
    return {"key": key_of("said", None, text), "kind": "said", "ref": None, "at": None, "text": text, "model": "用户后来补上的一件安排", "acts": None, "depart": None}


def build(picked: dict, old=()) -> list[dict]:
    """从选中的那种去法里挑出要交代的。时间改过、重新算过的，以前处理过的同一件事不再问。"""
    out = []
    for x in picked.get("impacts", []):
        if x["level"] != HARD or x["kind"] not in KINDS:
            continue
        key = key_of(x["kind"], x.get("ref") or x.get("at"), x.get("title", ""))
        day = day_label(date.fromisoformat(x["day"])) if x.get("day") else ""
        text, model = {"event": (f"{day} {x.get('span', '')} 的「{x.get('title', '')}」", f"{day} {x.get('span', '')} 的安排"),
                       "trip": (f"行程「{x.get('title', '')}」",) * 2, "invite": (f"和{x.get('title', '')}的约（#{x.get('ref')}）",) * 2}[x["kind"]]
        before = next((o for o in old if o["key"] == key), {})
        out.append({"key": key, "kind": x["kind"], "ref": x.get("ref"), "at": x.get("at"), "text": text, "model": model,
                    "acts": before.get("acts"), "depart": before.get("depart")})      # acts：None 还没说怎么处理，{} 不用管，{要做的: 做完没有}
    return out + [o for o in old if o["kind"] == "said"]


def is_open(item: dict) -> bool:
    return item["acts"] is None or not all(item["acts"].values())


def apply(item: dict, action: str, depart: float | None = None) -> None:
    if depart:
        item["depart"] = depart
    if action == IGNORE:
        item["acts"] = {}
    elif action == DONE:
        item["acts"] = {k: True for k in item["acts"] or ("处理",)}
    else:
        item["acts"] = {**(item["acts"] or {}), action: False}


def vanish(item: dict) -> bool:
    """这件事从日历上没了：不用再通知谁。票还没退的不算完，日历删了票还在。→ 是不是因此办完了"""
    left = {k: v for k, v in (item["acts"] or {}).items() if k == REFUND}
    if not all(left.values()):
        return False
    item["acts"] = left
    return True


def state(item: dict) -> str:
    if item["acts"] is None:
        return "还没说怎么处理"
    return "、".join(f"{'已' if done else '要'}{k}" for k, done in item["acts"].items()) or "不用管"


# ---------------- 退票费 ----------------
def _at(t: datetime) -> str:
    return f"{t.month} 月 {t.day} 日 {t:%H:%M}"


def steps(depart: datetime) -> list[tuple[datetime, int]]:
    """[(这个时刻之前, 收百分之几)]，从早到晚。"""
    return [*((depart - timedelta(hours=h), pct) for h, pct in RULES), (depart - timedelta(minutes=ONLINE), LAST)]


def _fee(pct: int) -> str:
    return f"票价的 {pct}%" if pct else "不收手续费"


def departure(item: dict, tz) -> datetime | None:
    ts = item.get("depart") or item.get("at")
    return datetime.fromtimestamp(ts, tz) if ts else None


def refund_text(item: dict, now: datetime) -> str:
    t = departure(item, now.tzinfo)
    if t is None:
        return "告诉我票面上几点开车，我列出退票费什么时候涨。"
    left = [(until, pct) for until, pct in steps(t) if until > now]
    head = f"按 {_at(t)} 开车算" + ("" if item.get("depart") else "（**假设**：用的是这件事的开始时间，票面不是这个点就告诉我几点开）") + "："
    if not left:
        return head + f"离开车不到 {ONLINE} 分钟或者已经开了，网上退不了，要去车站窗口；开车以后不能退。"
    rows = [f"- {'现在退' if i == 0 else '再晚一档'}：{_fee(pct)}，到 {_at(until)} 为止" for i, (until, pct) in enumerate(left)]
    return "\n".join([head, *rows, f"再晚就只能去车站窗口。手续费最低 2 元，改签过的票另算；不是火车票的看买票的平台。规则是 {CHECKED} 在 12306 官网核对的，以退票页面显示的为准。"])


def next_rise(item: dict, now: datetime) -> str:
    """晚间提醒用的半句：下一次涨价是什么时候。"""
    t = departure(item, now.tzinfo)
    left = [(until, pct) for until, pct in steps(t) if until > now] if t else []
    if len(left) < 2:
        return f"{_at(left[0][0])} 以后网上就退不了了" if left else ""
    return f"{_at(left[0][0])} 以后手续费从 {left[0][1]}% 涨到 {left[1][1]}%"


def pending(item: dict, now: datetime) -> str:
    """没办完的一件事写成半句，会进会话，所以不带日历标题。"""
    if item["acts"] is None:
        return ("新撞上：" if item.get("late") else "") + f"{item['model']}还没说怎么处理"
    parts = []
    if item["acts"].get(NOTIFY) is False:
        parts.append("还没通知")
    if item["acts"].get(REFUND) is False:
        rise = next_rise(item, now)
        parts.append("票还没退" + (f"（{rise}）" if rise else ""))
    return f"{item['model']}{'，'.join(parts)}"
