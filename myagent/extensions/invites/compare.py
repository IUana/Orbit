"""对照和出方案：去了会撞上什么、要付出什么代价、有没有更合适的时间、建议选哪个。

全部是代码算的，不调模型，所以可以逐条测试，也不会顺着用户的语气变。每条影响都写明出处（basis），并分两种说法：
text 给用户看，可以带日历标题；model 给主模型，只有时间（日历标题和邮件内容是外部文字，不变量 7）。
"""
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from ...personal.clock import WEEKDAYS

HARD, SOFT, INFO = "hard", "soft", "info"      # 撞上了 / 有代价但能去 / 提一句
_ORDER = {HARD: 0, SOFT: 1, INFO: 2}
EARLIEST, LATEST = 6 * 60, 23 * 60 + 30        # 当天往返：最早几点出门、最晚几点到家
CIVIL, CIVIL_LATE = 7 * 60, 22 * 60 + 30       # 换时间时不建议比这更早出门、更晚到家，除非原来就更早、更晚
MOVE_DAYS = 21                                 # 改期往后找三周
MAX_STEPS = 6                                  # 学习目标一天最多排几步（和 learning.goal.MAX_CAP 一致，测试核对）
BUSY_HOURS = 4                                 # 占掉这么久，那天就当没法推进目标
MEAL_STARTS = (*range(11 * 60, 13 * 60 + 1, 30), *range(17 * 60, 20 * 60 + 1, 30))
STARTS = tuple(range(8 * 60, 20 * 60 + 1, 30))


def day_label(d: date) -> str:
    return f"{d.month} 月 {d.day} 日（周{WEEKDAYS[d.weekday()]}）"


def hm(minutes: int) -> str:
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"


def spell(minutes: float) -> str:
    h, m = divmod(int(round(minutes)), 60)
    return f"{h} 小时 {m} 分" if h and m else f"{h} 小时" if h else f"{m} 分钟"


def num_text(x: float) -> str:
    return f"{x:.1f}".rstrip("0").rstrip(".")


@dataclass
class Plan:
    """一种去法：哪天几点见、待多久、住几晚、单程多少分钟。"""
    day: date
    start: int
    hours: float
    nights: int
    way: int
    tz: object
    leave_at: datetime | None = None           # 查到了真的车次：按车次的点算
    home_at: datetime | None = None

    def _at(self, d: date, minutes: float) -> datetime:
        return datetime.combine(d, time(0), tzinfo=self.tz) + timedelta(minutes=minutes)

    @property
    def end(self) -> datetime:
        return self._at(self.day + timedelta(days=self.nights), 15 * 60) if self.nights else self._at(self.day, self.start + self.hours * 60)

    @property
    def leave(self) -> datetime:
        return self.leave_at or self._at(self.day, self.start - self.way)

    @property
    def home(self) -> datetime:
        return self.home_at or self.end + timedelta(minutes=self.way)

    def fits_one_day(self) -> bool:
        return self.leave >= self._at(self.day, EARLIEST) and self.home <= self._at(self.day, LATEST)

    def moved(self, **kw) -> "Plan":
        return Plan(**{**{k: getattr(self, k) for k in ("day", "start", "hours", "nights", "way", "tz")}, **kw})


@dataclass
class Facts:
    """拿来对照的东西，由 __init__.py 收集好。events(哪天) → 那天的日程。"""
    events: object
    now: datetime
    trips: object = lambda a, b: []            # (开始, 结束) → 重叠的行程
    invites: tuple = ()                        # 别的邀约：{id, who, day, stage}
    goals: tuple = ()                          # 有进度的目标：{id, title, left, days_left, behind}
    deadlines: tuple = ()                      # {id, text, due, mail}
    jobs: tuple = ()                           # 用户自己设的提醒：{id, text, kind, days, minute, at}


def same_thing(title: str, who: str, city: str) -> bool:
    """日历里的这件事是不是就是这次见面：用户答应以后常常自己记一笔，或者买了票自动进了日历。不能算撞上自己。
    只提到城市的不算（“杭州客户来访”是另一件事），要有车次或者“去杭州”。"""
    if len(who) >= 2 and who in title:
        return True
    return city != "" and city in title and bool(re.search(rf"\b[GDCKTZ]\d{{1,4}}\b|去{re.escape(city)}", title, re.A))


def _impact(level, kind, text, basis, model=None, **more) -> dict:
    """more：撞上的是哪件事（title / span / day / at / ref），去了以后逐件处理时用。"""
    return {"level": level, "kind": kind, "text": text, "model": model or text, "basis": basis, **more}


def impacts(p: Plan, facts: Facts) -> list[dict]:
    out, tz = [], p.tz
    a, b = p.leave.timestamp(), p.home.timestamp()
    days = [p.leave.date() + timedelta(days=i) for i in range((p.home.date() - p.leave.date()).days + 1)]

    def when(ts: float) -> str:
        t = datetime.fromtimestamp(ts, tz)
        return f"{t:%H:%M}" if t.date() == p.day else f"{t.month} 月 {t.day} 日 {t:%H:%M}"

    if p.leave < facts.now:
        out.append(_impact(HARD, "now", f"要 {p.leave:%H:%M} 出门，已经来不及了", "现在的时间"))
    seen = set()
    for d in days:
        for ev in facts.events(d):
            key = (ev["title"], ev["start_ts"])
            if key in seen:
                continue
            seen.add(key)
            if ev["all_day"]:
                out.append(_impact(SOFT, "event", f"那天日历上有全天事项「{ev['title'][:30]}」", "日历", "那天日历上有全天事项"))
            elif ev["end_ts"] > a and ev["start_ts"] < b:
                span = f"{when(ev['start_ts'])}–{when(ev['end_ts'])}"
                out.append(_impact(HARD, "event", f"撞上 {span} 的「{ev['title'][:30]}」", "日历", f"撞上日历里 {span} 的安排",
                                   title=ev["title"][:30], span=span, day=d.isoformat(), at=ev["start_ts"]))
    late = p.home.hour * 60 + p.home.minute
    if late >= 21 * 60 + 30 or late < EARLIEST:            # 到家太晚，第二天早上的事也算进来
        morning = p.home.date() + timedelta(days=late >= EARLIEST)
        first = min((e for e in facts.events(morning) if not e["all_day"] and e["start_ts"] >= b
                     and datetime.fromtimestamp(e["start_ts"], tz).date() == morning), key=lambda e: e["start_ts"], default=None)
        if first and (t := datetime.fromtimestamp(first["start_ts"], tz)).hour < 10:
            out.append(_impact(SOFT, "morning", f"{p.home:%H:%M} 才到家，第二天 {t:%H:%M} 就有「{first['title'][:30]}」", "日历",
                               f"{p.home:%H:%M} 才到家，第二天 {t:%H:%M} 就有安排"))
    out += [_impact(HARD, "trip", f"和行程「{t['goal'][:40]}」重叠", f"行程 {t['id']}", title=t["goal"][:40], ref=t["id"], at=t.get("deadline")) for t in facts.trips(days[0], days[-1])]
    out += [_impact(HARD, "invite", f"同一天{x['who'] or '还有人'}也约了你（#{x['id']}，{x['stage']}）", f"邀约 #{x['id']}", title=x["who"] or "朋友", ref=x["id"])
            for x in facts.invites if x["day"] and days[0] <= x["day"] <= days[-1]]
    out += _goal_impacts(p, facts, days)
    for x in facts.deadlines:
        what, basis = f"「{x['text'][:40]}」", "邮件里的截止日" if x["mail"] else f"任务 {x['id']}"
        plain = "一封邮件里的截止日" if x["mail"] else what
        if a <= x["due"] <= b:
            out.append(_impact(HARD, "deadline", f"{what}{when(x['due'])} 截止，那时你在外面", basis, f"{plain}{when(x['due'])} 截止，那时用户在外面"))
        elif b < x["due"] <= b + 86400:
            left = spell((x["due"] - b) // 60)
            out.append(_impact(SOFT, "deadline", f"{what}{when(x['due'])} 截止，到家后只剩 {left}", basis, f"{plain}{when(x['due'])} 截止，到家后只剩 {left}"))
    for j in facts.jobs:
        hits = [j["at"]] if j["kind"] == "once" else [p._at(d, j["minute"]).timestamp() for d in days if d.weekday() in j["days"]]
        out += [_impact(INFO, "reminder", f"{when(ts)} 有提醒「{j['text'][:30]}」，那时你在外面", f"提醒 {j['id']}") for ts in hits if ts and a <= ts <= b]
    return sorted(out, key=lambda x: _ORDER[x["level"]])


def _goal_impacts(p: Plan, facts: Facts, days: list[date]) -> list[dict]:
    """去了以后每天要多做多少。只算有进度的目标（学习目标）；按“那几天一步都没做”算。"""
    def busy(d):
        a, b = max(p.leave, p._at(d, 0)), min(p.home, p._at(d, 24 * 60))
        return (b - a).total_seconds() / 3600 >= BUSY_HOURS

    out, today = [], facts.now.date()
    for g in facts.goals:
        last = today + timedelta(days=g["days_left"] - 1)
        lost = sum(1 for d in days if today <= d <= last and busy(d))
        if not lost or g["left"] <= 0:
            continue
        name, basis, rest = f"目标「{g['title'][:30]}」", f"目标 {g['id']}", g["days_left"] - lost
        head = f"{name}还剩 {g['left']} 步、{g['days_left']} 天"
        if rest <= 0:
            out.append(_impact(HARD, "goal", f"{head}，去了就没有别的日子做了", basis))
            continue
        old, new = g["left"] / g["days_left"], g["left"] / rest
        change = f"{head}；少 {lost} 天，每天从 {num_text(old)} 步变成 {num_text(new)} 步"
        if new > MAX_STEPS >= old:
            out.append(_impact(HARD, "goal", change + "，超过一天能排的量", basis))
        elif new - old >= 0.15 or g["behind"]:
            out.append(_impact(SOFT, "goal", change + ("（现在已经落后）" if g["behind"] else ""), basis))
    return out


def _hard(found: list[dict]) -> list[dict]:
    return [x for x in found if x["level"] == HARD]


def _option(key: str, label: str, p: Plan | None, found: list[dict]) -> dict:
    where = {"day": p.day.isoformat(), "start": p.start, "hours": p.hours, "nights": p.nights, "leave": p.leave.isoformat(),
             "home": p.home.isoformat(), "exact": bool(p.leave_at and p.home_at)} if p else {}
    return {"key": key, "label": label, "impacts": found, **where}


def _shift(p: Plan, facts: Facts, meal: bool) -> tuple[Plan, list[dict]] | None:
    """同一天换个钟点、或者少待一会儿，能不能避开。先保时长，再离原来的点近。"""
    early, late = min(p.leave, p._at(p.day, CIVIL)), max(p.home, p._at(p.day, CIVIL_LATE))
    least, hours = max(1.5 if meal else 2.0, p.hours / 2), p.hours
    while hours >= least:
        for start in sorted(MEAL_STARTS if meal else STARTS, key=lambda s: abs(s - p.start)):
            q = p.moved(start=start, hours=hours)
            if q.fits_one_day() and q.leave >= early and q.home <= late and not _hard(found := impacts(q, facts)):
                return q, found
        hours -= 1
    return None


def _move(p: Plan, facts: Facts) -> tuple[Plan, list[dict]] | None:
    """往后三周里最合适的一天：不撞东西 → 代价少 → 周末 → 离得近。"""
    best = None
    for i in range(1, MOVE_DAYS + 1):
        q = p.moved(day=p.day + timedelta(days=i))
        found = impacts(q, facts)
        if _hard(found):
            continue
        key = (sum(x["level"] == SOFT for x in found), q.day.weekday() < 5, i)
        if best is None or key < best[0]:
            best = key, q, found
    return best and best[1:]


def options(p: Plan, facts: Facts, *, local: bool, meal: bool) -> tuple[list[dict], str]:
    """→ (两到三种选择, 建议选哪种)。没撞上东西就不必换时间，只有去和不去。"""
    found = impacts(p, facts)
    label = f"去，住 {p.nights} 晚" if p.nights else "去" if local else "当天往返"
    out, rec = [_option("go", label, p, found)], "go"
    if _hard(found):
        rec = "decline"
        if not p.nights and (hit := _shift(p, facts, meal)):
            rec = "shift"
            out.append(_option(rec, f"同一天，改成 {hm(hit[0].start)} 见、待 {num_text(hit[0].hours)} 小时", *hit))
        elif hit := _move(p, facts):
            rec = "move"
            out.append(_option(rec, f"改到 {day_label(hit[0].day)}", *hit))
    out.append(_option("decline", "这次婉拒", None, []))
    return out, rec


def reason(opts: list[dict], rec: str, calendar: str, field: str = "text") -> str:
    """为什么建议选它。field：text 给用户看，model 给主模型。"""
    go = opts[0]["impacts"]
    hard, soft = _hard(go), [x for x in go if x["level"] == SOFT]
    if rec == "go":
        why = f"没有撞到已有安排，只是{soft[0][field]}" if soft else "没有撞到已有安排，也不耽误目标和截止日"
    else:
        first = hard[0][field] + (f"（一共 {len(hard)} 处冲突）" if len(hard) > 1 else "")
        why = {"shift": f"原来的时间{first}；换到这个点就避开了，还是同一天",
               "move": f"原来那天{first}；这一天没有冲突",
               "decline": f"原来那天{first}；往后三周也没找到不冲突的日子"}[rec]
    return why + ("" if calendar == "ok" else "。不过这次没有核对到日历，答应之前自己再看一眼日程")
