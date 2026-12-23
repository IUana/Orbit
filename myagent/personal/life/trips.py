"""差旅 = 行程规划（D38 / D58）。只排行程，不订任何东西（不变量 12）。

流程：
    /trip 12-20 从北京去上海 3 天 参加 XX 会议 预算 3000（或主 agent 调 travel_plan）
    → 代码解析日期、地点、天数、出发地、预算（解析不了日期 / 地点才让后台模型补，补出来的同样过代码校验；
      出发地、预算、偏好都可以不说：没出发地不查火车、没预算按中档）
    → 读 ICS 日历，代码列出行程期间的已有日程（冲突）和与其他行程的重叠
    → 差旅 agent（`travel.py`，D58）用 12306 / Open-Meteo / OSM 的真实数据排 JSON 行程，代码校验后渲染
    → 预览卡；确认后存成 trip 任务（tasks 表，分类固定是生活）+ PA_HOME/trips/<task_id>.md（不写 Vault）
    → 想改：travel_revise / `/trip revise <id> 意见`，接着同一份差旅会话改，出新预览；确认后覆盖原行程
    → 出发前一天早报一行提示；临时加的行程出发不到 24 小时，用第 3 条紧急配额提醒一次
    → 回来后晚间消息问一次：要不要记差旅账 / 复盘；行程期间的账自动关联到这次行程

外部内容边界：日历条目的标题是外部内容，不进模型 prompt（不变量 7）。冲突由代码列在预览卡里，
模型只拿到“哪天几点到几点有安排”这样的时间段。
"""
import asyncio
import inspect
import json
import logging
import re
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path

from ...llm import parse_json
from ...tools import Tool, ToolError, params
from ..daily.sources.calendar import _urlopen_text, parse_ics
from ..tasks import create_task, get_task, list_tasks, set_status

log = logging.getLogger("myagent.trips")

MAX_DAYS = 30
CARD_CHARS = 8000                  # D58 的行程带车次 / 天气 / 来源，约 4–5 千字；飞书卡片整体上限 30KB
DEFAULT_DEPART = time(8, 0)        # 没说几点出发时按 08:00 算“出发时间”，只用来判断提醒时机
RETURN_TTL_DAYS = 3                # 回来 3 天后任务到期，晚间问“继续 / 改期 / 关闭”
UNVERIFIED = ("> ⚠️ 车次、余票、票价是查询那一刻的 12306 数据，下单前以 12306 为准；开放时间来自 OpenStreetMap，"
              "标“建议，未核实”的是模型补充的；航班没有查询。系统不会订票或付款。")

_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
           "半": 0}
_REL_DAYS = {"今天": 0, "明天": 1, "后天": 2, "大后天": 3}
_DATE_RE = re.compile(r"(?<!\d)(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})[日号]?(?!\d)")
_TIME_RE = re.compile(r"(?<!\d)(\d{1,2})[:：](\d{2})(?!\d)")
_DAYS_RE = re.compile(r"(\d{1,2}|[一两二三四五六七八九十]{1,2})\s*(?:天|日游)")
_WEEK_RE = re.compile(r"(?:一|1)\s*(?:周|星期|个星期)")
_ORIGIN_RE = re.compile(r"从\s*([一-龥]{2,8}?)\s*(?:出发)?(?=去|到|前往|飞|坐|乘|，|,|\s|$)")
_BUDGET_RE = re.compile(r"预算\s*(?:是|为|大概|约|在|压到|降到|控制在|不超过)?\s*(\d+(?:\.\d+)?|[一两二三四五六七八九十]{1,2}(?=万|千))\s*(万|千|[kK])?\s*(?:元|块)?(?:以内|左右)?"
                        r"|(\d+(?:\.\d+)?)\s*(万|千|[kK])?\s*(?:元|块)\s*(?:以内|以下|之内)")
_PLACE_RE = re.compile(r"(?:去|到|前往|飞|赴)\s*([一-龥A-Za-z·]{2,12}?)"
                       r"(?=出差|开会|参加|参会|玩|旅游|旅行|调研|面试|看|探亲|待|呆|住|\s|\d|，|,|。|$)")

# 返程时段（12-12）：以前返程固定从 12:00 起查最早的 10 趟。现在先认用户说的时段，没说就查全天均匀抽样
_PERIODS = {"早上": ("06:00", "12:00"), "上午": ("06:00", "12:00"), "中午": ("11:00", "14:00"),
            "下午": ("12:00", "18:00"), "傍晚": ("16:00", "20:00"), "晚上": ("18:00", "24:00"), "夜里": ("18:00", "24:00")}
_PM = ("下午", "傍晚", "晚上", "夜里")
_RET_KW = r"(?:返程|回程|回来|返回|回去)"
_PERIOD = r"(早上|上午|中午|下午|傍晚|晚上|夜里)"
_CLOCK = r"(\d{1,2})(?:[:：](\d{2})|点(半|\d{1,2})?分?)"
_QUAL = r"\s*(以后|之后|后|以前|之前|前|左右)?"
_LAST_DAY = r"(?:最后一天|走的那天|离开那天)?\s*"
_RET_AFTER_RE = re.compile(_LAST_DAY + _RET_KW + r"\s*(?:时间)?\s*(?:要|想|在|是|改到|改成|改在|定在|安排在|大概|约)?\s*"
                           + _PERIOD + r"?\s*(?:" + _CLOCK + _QUAL + r")?")
_RET_BEFORE_RE = re.compile(_LAST_DAY + _PERIOD + r"\s*(?:" + _CLOCK + _QUAL + r")?\s*(?:再|才)?\s*" + _RET_KW)


def _fmt_min(m: int) -> str:
    m = max(0, min(m, 24 * 60))
    return f"{m // 60:02d}:{m % 60:02d}"


def _window(period, hh, mm, half, qual) -> tuple[str, str] | None:
    if hh is not None:
        h = int(hh)
        if period in _PM and h < 12:
            h += 12
        minute = int(mm) if mm else (30 if half == "半" else int(half) if half and half.isdigit() else 0)
        if h > 24 or minute > 59:
            return None
        t = h * 60 + minute
        if qual in ("以后", "之后", "后"):
            return _fmt_min(t), "24:00"
        if qual in ("以前", "之前", "前"):
            return "00:00", _fmt_min(t)
        return _fmt_min(t - 60), _fmt_min(t + 120)          # “返程 18:00” = 18 点前后，留出余量
    return _PERIODS.get(period) if period else None


def parse_return_window(text: str) -> tuple[tuple[str, str] | None, str]:
    """从原话里认出返程时段，返回 (时段, 去掉这段话后的文本)。认不出返回 (None, 原文)。"""
    for rx in (_RET_AFTER_RE, _RET_BEFORE_RE):
        for m in rx.finditer(text):
            period, hh, mm, half, qual = m.groups()
            win = _window(period, hh, mm, half, qual)
            if win:
                return win, text[:m.start()] + " " + text[m.end():]
    return None, text


PARAMS_PROMPT = """你是差旅参数补全器。用户用一句话描述了一次出行，请抽取参数。今天是 {today}（{weekday}）。
只根据原话，不要编造；原话里没有的字段填 null。日期用 YYYY-MM-DD。

原话：{text}

只输出 JSON：{{"start": "YYYY-MM-DD", "days": 3, "place": "上海", "purpose": "参加会议"}}"""

WEEKDAYS = "一二三四五六日"


# ---------------- 解析 ----------------
def _cn_int(s: str) -> int | None:
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if len(s) == 2 and s[0] == "十":
        return 10 + _CN_NUM.get(s[1], 0)
    if len(s) == 2 and s[1] == "十":
        return _CN_NUM.get(s[0], 0) * 10
    return _CN_NUM.get(s)


def _budget(m) -> float:
    num, unit = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
    value = float(num) if num[0].isdigit() else float(_cn_int(num) or 0)    # “预算两千”
    return value * {"万": 10000, "千": 1000, "k": 1000, "K": 1000}.get(unit or "", 1)


def parse_request(text: str, today: date) -> dict:
    """确定性解析。返回 {start, days, place, purpose, depart, origin, budget, missing, notes}；
    缺日期 / 地点写进 missing（出发地、预算可以不说）。"""
    rest, notes = " " + text.strip() + " ", []
    budget = None
    bm = _BUDGET_RE.search(rest)
    if bm:
        budget, rest = _budget(bm), rest[:bm.start()] + " " + rest[bm.end():]
    origin = None
    om = _ORIGIN_RE.search(rest)
    if om:
        origin, rest = om.group(1), rest[:om.start()] + " " + rest[om.end():]
    return_window, rest = parse_return_window(rest)     # 先于出发时刻：“返程 18:00 后”里的时刻不是出发时刻
    start = None
    for word, back in sorted(_REL_DAYS.items(), key=lambda x: -len(x[0])):
        if word in rest:
            start, rest = today + timedelta(days=back), rest.replace(word, " ", 1)
            break
    dates = list(_DATE_RE.finditer(rest))
    end = None
    if start is None and dates:
        start = _mkdate(dates[0], today)
        if len(dates) > 1:          # “12-20 到 12-22”：第二个日期是返程
            end = _mkdate(dates[1], today, after=start)
        for m in reversed(dates[:2]):
            rest = rest[:m.start()] + " " + rest[m.end():]
    depart = DEFAULT_DEPART
    tm = _TIME_RE.search(rest)
    if tm and int(tm.group(1)) < 24 and int(tm.group(2)) < 60:
        depart, rest = time(int(tm.group(1)), int(tm.group(2))), rest[:tm.start()] + " " + rest[tm.end():]
    days = None
    dm = _DAYS_RE.search(rest)
    if dm:
        days, rest = _cn_int(dm.group(1)), rest[:dm.start()] + " " + rest[dm.end():]
    elif _WEEK_RE.search(rest):
        wm = _WEEK_RE.search(rest)
        days, rest = 7, rest[:wm.start()] + " " + rest[wm.end():]
    elif end is not None:
        days = (end - start).days + 1
    pm = _PLACE_RE.search(rest)
    place = None
    if pm:
        place, rest = pm.group(1), rest[:pm.start()] + " " + rest[pm.end():]
    words = [w.strip("，,。、") for w in re.sub(r"[，,。、]", " ", rest).replace("待", " ").replace("呆", " ").split()]
    words = [w for w in words if w and w not in ("到", "至", "~", "-", "—")]
    purpose = " ".join(words).strip("，,。 ") or None
    missing = [k for k, v in (("start", start), ("place", place)) if v is None]
    if days is None and not missing:
        days = 1
        notes.append("没说天数，先按 1 天排")
    return {"start": start, "days": days, "place": place, "purpose": purpose, "depart": depart,
            "origin": origin, "budget": budget, "return_window": return_window, "missing": missing, "notes": notes}


_DAYS_SET_RE = re.compile(r"(?:改成|改为|变成|一共|总共|共)\s*(\d{1,2}|[一两二三四五六七八九十]{1,2})\s*天")
_DAYS_ADD_RE = re.compile(r"(加|多待|多玩|多住|延长|少待|少玩|少住|减|缩短)\s*(\d{1,2}|[一两二三四五六七八九十]{1,2})\s*天")


def revise_params(p: dict, feedback: str, today: date) -> dict:
    """修改意见里的日期 / 天数 / 预算由代码改（“改成 4 天”“多待一天”“12-21 出发”“预算 2000”），
    其余意见（换车次、加景点）原样交给差旅 agent。“加一天”不能按“1 天”理解，所以不直接复用 parse_request 的天数。"""
    p = dict(p)
    change = parse_request(feedback, today)
    if change["start"] is not None:
        p["start"] = change["start"]
    m = _DAYS_SET_RE.search(feedback)
    a = _DAYS_ADD_RE.search(feedback)
    if m:
        p["days"] = _cn_int(m.group(1))
    elif a:
        n = _cn_int(a.group(2)) or 0
        p["days"] = int(p["days"]) + (n if a.group(1) in ("加", "多待", "多玩", "多住", "延长") else -n)
    elif change["start"] is not None and _DAYS_RE.search(feedback):
        p["days"] = change["days"]
    if change.get("budget"):
        p["budget"] = change["budget"]
    if change.get("origin"):
        p["origin"] = change["origin"]
    if change.get("return_window"):
        p["return_window"] = change["return_window"]
    return p


def _mkdate(m, today: date, after: date | None = None) -> date:
    year = int(m.group(1)) if m.group(1) else today.year
    try:
        d = date(year, int(m.group(2)), int(m.group(3)))
    except ValueError:      # “2-30”“13-01”：Python 的英文报错会原样到用户面前（12-12 防呆测试 b06）
        raise ValueError(f"日期 {m.group(0)} 不存在，请检查月份和日期") from None
    ref = after or today
    if not m.group(1) and d < ref:       # 1 月说“12-20”指的是今年年底；12 月说“01-05”指明年
        d = date(year + 1, d.month, d.day)
    return d


def validate(p: dict, today: date) -> dict:
    """模型补出来的参数也要过这一关：日期不能是过去、天数 1–30、地点要有。"""
    if p.get("start") is None or not p.get("place"):
        raise ValueError("没看出出发日期或目的地。写法：/trip 12-20 去上海 3 天 参加会议")
    if p["start"] < today:
        raise ValueError(f"出发日期 {p['start']} 已经过去了")
    if not p.get("days") or not 1 <= int(p["days"]) <= MAX_DAYS:
        raise ValueError(f"天数要在 1–{MAX_DAYS} 之间")
    p["days"] = int(p["days"])
    p["end"] = p["start"] + timedelta(days=p["days"] - 1)
    p["place"] = str(p["place"]).strip()[:20]
    p["purpose"] = (str(p.get("purpose") or "").strip()[:60]) or None
    return p


async def fill_params(llm, text: str, today: date, parsed: dict) -> dict:
    """代码解析不全时让后台模型补。只补缺的字段，代码解析出来的优先。"""
    raw = await llm.complete([{"role": "user", "content": PARAMS_PROMPT.format(
        today=today.isoformat(), weekday="周" + WEEKDAYS[today.weekday()], text=text[:300])}], json_mode=True)
    got = parse_json(raw)
    out = dict(parsed)
    if out["start"] is None and got.get("start"):
        try:
            out["start"] = date.fromisoformat(str(got["start"]))
        except ValueError:
            pass
    if out["place"] is None and got.get("place"):
        out["place"] = str(got["place"])
    if out["days"] is None and isinstance(got.get("days"), int):
        out["days"] = got["days"]
    if not out.get("purpose") and got.get("purpose"):
        out["purpose"] = str(got["purpose"])
    if out["days"] is None:
        out["days"] = 1
        out["notes"] = out.get("notes", []) + ["没说天数，先按 1 天排"]
    return out


# ---------------- 冲突检查 ----------------
async def fetch_ics_texts(urls: list[str], fetcher=None) -> list[str]:
    texts = []
    for url in urls:
        if fetcher is None:
            texts.append(await asyncio.to_thread(_urlopen_text, url))
        else:
            res = fetcher(url)
            res = await res if inspect.isawaitable(res) else res
            texts.append(res.decode("utf-8", errors="replace") if isinstance(res, bytes) else res)
    return texts


def calendar_conflicts(ics_texts: list[str], start: date, days: int, tz) -> list[dict]:
    out = []
    for i in range(days):
        d = start + timedelta(days=i)
        for text in ics_texts:
            for ev in parse_ics(text, d, tz=tz):
                out.append({"date": d.isoformat(), "title": ev["title"], "all_day": ev.get("all_day", False),
                            "time": "全天" if ev.get("all_day") else f"{ev['start'][11:16]}–{ev['end'][11:16]}"})
    return out


def trip_dates(task: dict) -> tuple[date, date]:
    c = task["constraints"]
    return date.fromisoformat(c["start"]), date.fromisoformat(c["end"])


def overlapping_trips(store, start: date, end: date, *, exclude: str | None = None) -> list[dict]:
    out = []
    for t in list_tasks(store, statuses=("draft", "active")):
        if t["kind"] != "trip" or t["id"] == exclude:
            continue
        s, e = trip_dates(t)
        if s <= end and start <= e:
            out.append(t)
    return out


# ---------------- 草稿与预览 ----------------
def _fmt_dates(start: date, end: date) -> str:
    def one(d):
        return f"{d:%m-%d} 周{WEEKDAYS[d.weekday()]}"
    return one(start) if start == end else f"{one(start)} → {one(end)}"


def render_markdown(p: dict, conflicts: list[dict], overlaps: list[dict], body: str) -> str:
    head = [f"# 行程：{p['place']}" + (f" · {p['purpose']}" if p.get("purpose") else ""),
            "", f"- 日期：{_fmt_dates(p['start'], p['end'])}（{p['days']} 天），出发时间按 {p['depart']:%H:%M} 计",
            f"- 目的地：{p['place']}"]
    if p.get("notes"):
        head.append("- 说明：" + "；".join(p["notes"]))
    if p.get("calendar_error"):
        head.append(f"- ⚠️ 日历读取失败，没检查冲突：{p['calendar_error']}")
    elif conflicts:
        head.append("- ⚠️ 行程期间日历里已有安排：")
        head += [f"  - {c['date'][5:]} {c['time']} {c['title']}" for c in conflicts]
    else:
        head.append("- 日历：行程期间没有已有安排" + ("" if p.get("calendar_checked") else "（没有配置日历）"))
    if p.get("return_window") and p["days"] > 1:
        a, b = p["return_window"]
        head.append(f"- 返程时段：{a}–{b}（按你的要求查的车次）")
    for t in overlaps:
        s, e = trip_dates(t)
        head.append(f"- ⚠️ 和已有行程重叠：{t['goal']}（{s:%m-%d} → {e:%m-%d}，`{t['id']}`）")
    return "\n".join(head + ["", UNVERIFIED, "", body.strip(), ""])


def _serialize(p: dict) -> dict:
    return {**p, "start": p["start"].isoformat(), "end": p["end"].isoformat(), "depart": p["depart"].strftime("%H:%M")}


def new_preview_id() -> str:
    return f"trip-{uuid.uuid4().hex[:8]}"


def save_preview(store, p: dict, markdown: str, *, pid: str | None = None, replaces: str | None = None) -> dict:
    """replaces：修改已确认的行程时填原 trip 任务的 id，确认后覆盖它而不是新建。"""
    pid = pid or new_preview_id()
    payload = {"preview_id": pid, "params": _serialize(p), "markdown": markdown, "status": "pending",
               **({"replaces": replaces} if replaces else {})}
    store.kv_set(f"trip_preview:{pid}", payload)
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"行程预览：{p['place']} {_fmt_dates(p['start'], p['end'])}"}},
        "elements": [
            {"tag": "markdown", "content": markdown[:CARD_CHARS]},
            {"tag": "action", "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": "确认，存为行程"}, "type": "primary",
                 "value": {"kind": "trip_preview", "preview_id": pid, "action": "accept"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "丢弃"}, "type": "default",
                 "value": {"kind": "trip_preview", "preview_id": pid, "action": "discard"}},
            ]},
        ],
    }
    return {**payload, "card": card}


def commit_preview(store, clock, home: Path, pid: str) -> dict:
    """确认：写 trip 任务（分类固定是生活，状态 active）和 PA_HOME/trips/<task_id>.md。"""
    payload = store.kv_get(f"trip_preview:{pid}")
    if not payload or payload.get("status") != "pending":
        raise ValueError(f"找不到待确认的行程预览 {pid}（可能已确认或丢弃）")
    p = payload["params"]
    tz = clock.now().tzinfo
    depart = datetime.combine(date.fromisoformat(p["start"]), time.fromisoformat(p["depart"]), tzinfo=tz)
    end_day = datetime.combine(date.fromisoformat(p["end"]), time(23, 59), tzinfo=tz)
    goal = f"{p['place']}" + (f" · {p['purpose']}" if p.get("purpose") else "") + f"（{p['start'][5:]} 起 {p['days']} 天）"
    constraints = {k: p.get(k) for k in ("place", "purpose", "start", "end", "days", "depart", "origin", "budget",
                                         "plan_id", "return_window", "hotel_tier")}
    expires = end_day.timestamp() + RETURN_TTL_DAYS * 86400
    old = get_task(store, payload["replaces"]) if payload.get("replaces") else None
    if old is not None and old["kind"] == "trip" and old["status"] == "active":
        with store.db:     # 改的是已确认的行程：原地更新，账目关联和提醒都跟着这个 id
            store.db.execute("UPDATE tasks SET goal = ?, deadline = ?, constraints_json = ?, expires_at = ?, "
                             "updated_at = ? WHERE id = ?",
                             (goal, depart.timestamp(), json.dumps(constraints, ensure_ascii=False), expires,
                              clock.time(), old["id"]))
        for key in (f"trip_noticed:{old['id']}", f"trip_alerted:{old['id']}"):
            store.kv_set(key, False)        # 日期可能变了：提醒重新算
        task = old
    else:
        task = create_task(store, clock, kind="trip", goal=goal, space="life", deadline=depart.timestamp(),
                           constraints=constraints, status="active", expires_at=expires)
    path = Path(home) / "trips" / f"{task['id']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload["markdown"], encoding="utf-8")
    with store.db:
        store.db.execute("UPDATE tasks SET artifacts_json = ? WHERE id = ?",
                         (json.dumps([f"trips/{path.name}"], ensure_ascii=False), task["id"]))
    payload["status"] = "accepted"
    payload["task_id"] = task["id"]
    store.kv_set(f"trip_preview:{pid}", payload)
    return get_task(store, task["id"])


def discard_preview(store, pid: str) -> bool:
    payload = store.kv_get(f"trip_preview:{pid}")
    if not payload or payload.get("status") != "pending":
        return False
    payload["status"] = "discarded"
    store.kv_set(f"trip_preview:{pid}", payload)
    return True


# ---------------- 提醒与回程 ----------------
def active_trips(store) -> list[dict]:
    return [t for t in list_tasks(store, statuses=("active",)) if t["kind"] == "trip"]


def trip_for_date(store, ts: float, tz) -> str | None:
    """这一天在哪次行程里（含已完成的行程，回来后补记的账也能关联上）。"""
    d = datetime.fromtimestamp(ts, tz).date()
    for t in list_tasks(store, statuses=("active", "done")):
        if t["kind"] == "trip":
            s, e = trip_dates(t)
            if s <= d <= e:
                return t["id"]
    return None


def brief_lines(store, clock) -> list[str]:
    """早报：今天 / 明天出发的行程各一行。提过的行程记下来，紧急提醒就不再重复。"""
    today = clock.now().date()
    lines = []
    for t in active_trips(store):
        s, e = trip_dates(t)
        if s in (today, today + timedelta(days=1)):
            when = "今天" if s == today else "明天"
            lines.append(f"- {when}出发：{t['goal']}，草稿见 `/trip show {t['id']}`（车次等未核实，出发前确认）")
            store.kv_set(f"trip_noticed:{t['id']}", True)
    return lines


def due_departures(store, clock, within_hours: float = 24) -> list[dict]:
    """出发不到 24 小时、早报还没提过、也没紧急提醒过的行程（临时加的行程才会走到这里）。"""
    now = clock.time()
    out = []
    for t in active_trips(store):
        if t["deadline"] and now <= t["deadline"] <= now + within_hours * 3600:
            if not store.kv_get(f"trip_noticed:{t['id']}") and not store.kv_get(f"trip_alerted:{t['id']}"):
                out.append(t)
    return out


def returned_trips(store, clock) -> list[dict]:
    """已经回来（返程日 ≤ 今天）且还没问过“记账 / 复盘”的行程。只问一次。"""
    today = clock.now().date()
    return [t for t in active_trips(store)
            if trip_dates(t)[1] <= today and not store.kv_get(f"trip_return_asked:{t['id']}")]


def evening_section(store, clock) -> str | None:
    back = returned_trips(store, clock)
    if not back:
        return None
    lines = ["**🧳 出差回来了**"]
    for t in back:
        spent = trip_spent(store, t["id"])
        money = f"已关联 {spent:.0f} 元账目；" if spent else ""
        lines.append(f"- {t['goal']}：{money}还有没记的花销可以 `/记账 金额 备注 日期`（行程期间的日期会自动关联这次行程），"
                     f"想沉淀经验可以 `/复盘 这次出差`；结束了发 `/trip done {t['id']}`。")
        store.kv_set(f"trip_return_asked:{t['id']}", True)
    return "\n".join(lines)


def trip_spent(store, trip_id: str) -> float:
    r = store.db.execute("SELECT COALESCE(SUM(amount), 0) FROM ledger WHERE trip_id = ? AND currency = 'CNY'",
                         (trip_id,)).fetchone()
    return float(r[0] or 0)


# ---------------- 命令与工具 ----------------
def format_trip(store, home: Path, task: dict) -> str:
    s, e = trip_dates(task)
    path = Path(home) / "trips" / f"{task['id']}.md"
    body = path.read_text(encoding="utf-8") if path.is_file() else "（草稿文件不在了）"
    spent = trip_spent(store, task["id"])
    return (f"`{task['id']}` [{task['status']}] {task['goal']}（{s:%m-%d} → {e:%m-%d}）"
            + (f"，已关联账目 {spent:.2f} 元" if spent else "") + "\n\n" + body)


def list_trips_text(store) -> str:
    trips = [t for t in list_tasks(store, statuses=("draft", "active")) if t["kind"] == "trip"]
    if not trips:
        return "没有进行中的行程。用法：/trip 12-20 去上海 3 天 参加会议"
    return "进行中的行程：\n" + "\n".join(f"- `{t['id']}` {t['goal']}" for t in trips)


def finish_trip(store, clock, task_id: str, status: str = "done") -> dict:
    t = get_task(store, task_id)
    if t is None or t["kind"] != "trip":
        raise ValueError(f"找不到行程 {task_id}")
    return set_status(store, clock, task_id, status)


def make_trip_actions(store, home: Path):
    """行程的只读查看（D57）。确认 / 丢弃仍只能由用户在卡片或 /trip confirm 上做（D54 ⑧）。"""
    from ..actions import Action, empty, sub

    def trip_show(trip_id: str = "") -> str:
        if not trip_id:
            return list_trips_text(store)
        t = get_task(store, trip_id)
        if t is None or t["kind"] != "trip":
            raise ToolError(f"找不到行程 {trip_id}。")
        return format_trip(store, home, t)

    return [Action("trip_show", "查看行程：不给 trip_id 列出进行中的行程；给了就显示那份行程草稿和已关联的账。", trip_show,
                   params([], trip_id="string"), "/trip",
                   lambda arg: empty(arg) if not arg.strip() else
                   sub("show", "list", build=lambda r: {"trip_id": r[0] if r else ""})(arg), read_only=True)], {}


def make_travel_tools(planner, reviser, show=None) -> list[Tool]:
    """自然语言入口（D58）：主 agent 只拿到这两个工具，差旅 agent 和它的查询工具不直接暴露给主 agent。
    只生成预览、不落任务，确认由用户在卡片或 /trip confirm 上做（“自动”档，D47）。

    show(res)：把完整预览卡直接发给发起这一轮的渠道。发出去了就只给主 agent 一段摘要，
    免得它把四五千字的行程再逐字复述一遍（慢、费 token，飞书上还会发两遍）。"""
    async def wrap(res) -> str:
        tail = (f"[预览 {res['preview_id']}：请用户发 `/trip confirm {res['preview_id']}` 确认存为行程，"
                "或 `/trip discard` 丢弃；想改就用 travel_revise。不要替用户确认。]")
        if show is not None and await show(res):
            return (res["markdown"][:1500] + "\n…\n\n[完整行程预览卡会跟在这条回复后面发给用户，回复里只需概括要点、提醒没查到的信息，"
                    "不要重复全文。]\n" + tail)
        return res["markdown"][:6000] + "\n\n" + tail

    async def travel_plan(request: str) -> str:
        try:
            return await wrap(await planner(request))
        except ValueError as e:
            raise ToolError(str(e))

    async def travel_revise(trip_id: str, feedback: str) -> str:
        try:
            return await wrap(await reviser(trip_id, feedback))
        except ValueError as e:
            raise ToolError(str(e))

    return [
        Tool("travel_plan", "用户说要出差 / 出行（什么时候去哪里待多久，可带出发地、预算、偏好）时，交给差旅 agent 查车次、"
             "天气、景点、酒店后排逐日行程，返回预览。只做规划，不订票、不付款。request 传用户的原话。",
             params(["request"], request="string"), travel_plan),
        Tool("travel_revise", "用户想改一份行程（换车次、加景点、改天数、压预算……）时用。trip_id 是预览 id 或已确认的行程 id"
             "（trip_show 能列出），feedback 传用户的修改意见原话。返回新的预览，确认仍由用户做。",
             params(["trip_id", "feedback"], trip_id="string", feedback="string"), travel_revise),
    ]
