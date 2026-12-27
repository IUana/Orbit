"""定下来以后到出发前：每次早晚报之前重新对照一遍日历和行程，前一晚查天气，没办完的提一句。

有变化才写，写在早晚报里，不另外发消息；出发提醒只在早晚报都来不及提的时候用第 3 条配额。不盯余票。
这里写的话都会进会话，所以不带日历标题。
"""
import asyncio
import logging
from datetime import date, datetime, timedelta
from functools import partial

from ..travel.api import home_city, of_plan
from . import compare, todo, view
from .intake import LOCAL

log = logging.getLogger("myagent.invites")
SOON = 3 * 3600                # 早晚报都没赶上的，出门前这么久之内提醒
NET_SECONDS = 20
RAINY, HOT, COLD = 50, 35, 0   # 天气值得提的线：降水概率 %、最高温、最低温


def worth_saying(row: dict) -> bool:
    """这天的天气要不要提：下雨下雪起雾，或者太热太冷。"""
    hi, lo = row.get("tmax"), row.get("tmin")
    return (any(c in row["text"] for c in "雨雪雾雹") or (row.get("rain") or 0) >= RAINY
            or (hi is not None and hi >= HOT) or (lo is not None and lo <= COLD))


def sky(row: dict) -> str:
    d, hi, lo = date.fromisoformat(row["date"]), row.get("tmax"), row.get("tmin")
    temp = f" {lo:.0f}~{hi:.0f}℃" if hi is not None and lo is not None else ""
    rain = f"，降水概率 {row['rain']}%" if row.get("rain") else ""
    return f"{d.month} 月 {d.day} 日{row['text']}{temp}{rain}"


class Before:
    def __init__(self, invites):
        self.v, self.orbit, self.book, self.follow = invites, invites.orbit, invites.book, invites.follow
        self.store, self.clock = invites.store, invites.clock

    def _plan(self, inv: dict) -> compare.Plan:
        """用户选的那种去法，出门和到家的点照卡片上写的。"""
        p = inv["data"]["picked"]
        return compare.Plan(date.fromisoformat(p["day"]), p["start"], p["hours"], p["nights"], 0, self.v.tz,
                            leave_at=datetime.fromisoformat(p["leave"]), home_at=datetime.fromisoformat(p["home"]))

    # ---------------- 重新对照 ----------------
    async def look(self) -> tuple[dict[int, list[str]], str]:
        """定下来以后，日历和行程变了没有。→ ({编号: [新发现的，写成半句]}, 日历读到没有)。
        新撞上的加进要处理的清单；日历上已经没有的那件，不用再问。"""
        now = self.clock.now()
        plans = [(x, self._plan(x)) for x in self.book.list("settled")]
        plans = [(x, p) for x, p in plans if p.leave > now]
        if not plans:
            return {}, "ok"
        days = {p.leave.date() + timedelta(days=i) for _, p in plans for i in range((p.home.date() - p.leave.date()).days + 2)}
        cal = await self.v.calendar(sorted(days))
        return {x["id"]: said for x, p in plans if (said := self._changes(x, p, now, cal))}, cal[1]

    def _changes(self, inv: dict, p: compare.Plan, now: datetime, cal: tuple[dict, str]) -> list[str]:
        items = [dict(t) for t in inv["data"].get("todos") or []]
        known = {t["key"] for t in items}
        # 别的邀约（和它们的行程）决定的时候已经和这一条对照过，那边会处理，这里不重复问
        theirs = {t["id"] for x in self.book.list("settled") if x["id"] != inv["id"] and (t := of_plan(self.store, x["data"].get("plans") or []))}
        found = [x for x in compare.impacts(p, self.v.facts(p, now, inv["id"], cal)) if x["kind"] != "invite" and x.get("ref") not in theirs]
        fresh = [{**t, "late": True} for t in todo.build({"impacts": found}) if t["key"] not in known]
        said = [todo.pending(t, now) for t in fresh]
        if cal[1] == "ok":
            for t in items:
                if t["kind"] == "event" and todo.is_open(t) and not self._still_there(t, cal[0]) and todo.vanish(t):
                    said.append(f"{t['model']}已经不在日历上了，不用再管")
        if said:
            more = {"asks": inv["data"].get("asks", 1) + 1} if fresh else {}
            self.book.patch(inv["id"], todos=items + fresh, **more)
        return said

    def _still_there(self, t: dict, days: dict) -> bool:
        day = datetime.fromtimestamp(t["at"], self.v.tz).date()
        return any(todo.key_of("event", e["start_ts"], e["title"]) == t["key"] for e in days.get(day, []))

    # ---------------- 天气 ----------------
    async def weather(self, inv: dict) -> str:
        """去的那几天的天气，值得提才写。只送出城市名和坐标；查到一次就不再查。"""
        d, src = inv["data"], self.v.sources
        away, city = self.follow.away(inv), d["eff"]["city"] if d["eff"]["city"] != LOCAL else home_city(self.orbit)
        if d.get("weather") or src is None or not city:
            return ""
        try:
            geo = await asyncio.wait_for(src.geocode(city), NET_SECONDS)
            rows = await asyncio.wait_for(src.weather(geo, inv["day"], d["picked"]["nights"] + 1, self.clock.now().date()), NET_SECONDS)
        except Exception as e:
            log.info("invite weather failed: %s", type(e).__name__)
            return f"{city}的天气没查到" if away else ""           # 本地的天气自己看一眼窗外就行
        self.book.patch(inv["id"], weather=True)
        said = "，".join(sky(r) for r in rows if worth_saying(r))
        return f"{city} {said}" if said else ""

    # ---------------- 早晚报 ----------------
    async def evening(self) -> str | None:
        """没办完的每晚提一句；前一晚加上天气，和早报来不及说的出门时间。"""
        self.book.tidy()
        news, calendar = await self.look()
        tomorrow, lines = self.clock.now().date() + timedelta(days=1), []
        for x in self.book.list("settled"):
            gone = [s for s in news.get(x["id"], []) if "不在日历上" in s]        # 新撞上的已经在“没办完的”里
            eve = await self._last_call(x, calendar) if x["day"] == tomorrow else []
            if x["day"] == tomorrow and f"{view.leave(x):%H:%M}" <= self.orbit.cfg.morning_brief_at:
                eve.insert(0, f"明天{view.leaving(x)}")
                self.book.patch(x["id"], noticed=True)
            lines += self._line(x, eve + gone, self.follow.loose_ends(x))
        lines += [f"- {view.headline(x)}：就在明天，还没定（{x['label']}）。说定了告诉我一声，不去了发 `/邀约 {x['id']} 取消`。"
                  for x in self.book.list("deciding", "waiting") if x["day"] == tomorrow]
        return "**🤝 邀约**\n" + "\n".join(lines) if lines else None

    async def morning(self) -> str | None:
        """只写昨晚以后的变化；当天出发的，没办完的再提一次。"""
        self.book.tidy()
        news, calendar = await self.look()
        today, lines = self.clock.now().date(), []
        for x in self.book.list("settled"):
            if x["day"] == today:
                gone = [s for s in news.get(x["id"], []) if "不在日历上" in s]
                lines += self._line(x, await self._last_call(x, calendar) + gone, self.follow.loose_ends(x))
            else:
                lines += self._line(x, [], news.get(x["id"], []))
        return "**🤝 邀约**\n" + "\n".join(lines) if lines else None

    async def _last_call(self, inv: dict, calendar: str) -> list[str]:
        """出发前最后一次核对：天气，还有日历没读到要说清楚。"""
        out = [f"日历没读到（{calendar}），没核对有没有新撞上的事"] if calendar not in ("ok", "none") else []
        return out + [w for w in [await self.weather(inv)] if w]

    def _line(self, inv: dict, news: list[str], ends: list[str]) -> list[str]:
        if not news and not ends:
            return []
        tail = f"看详情发 `/邀约 {inv['id']}`，办完了说一声。" if ends else ""
        return [f"- {view.headline(inv)}：{'；'.join(news + ends)}。{tail}"]

    # ---------------- 当天 ----------------
    def _no_trip(self, inv: dict) -> bool:
        """没有存成行程的：出发由这里提。存了的归差旅提醒。"""
        return self.follow.trip(inv) is None

    def agenda(self) -> list[str]:
        """早报“今日日程”里的一行：约好的见面不在用户的日历上（日历只读）。"""
        rows = [x for x in self.book.list("settled") if x["day"] == self.clock.now().date() and self._no_trip(x)]
        for x in rows:
            self.book.patch(x["id"], noticed=True)
        return [f"- `{compare.hm(x['data']['picked']['start'])}` 见{view.whom(x)}，{view.leaving(x)}" for x in rows]

    def urgent(self) -> list[dict]:
        now = self.clock.time()
        return [{"text": f"🤝 出发提醒：{compare.hm(x['data']['picked']['start'])} 见{view.whom(x)}，{view.leaving(x)}。", "source": "invite",
                 "sent": partial(self.book.patch, x["id"], noticed=True)}
                for x in self.book.list("settled")
                if not x["data"].get("noticed") and self._no_trip(x) and 0 <= view.leave(x).timestamp() - now <= SOON]
