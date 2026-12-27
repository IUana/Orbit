"""路上要多久。外地先查真的车次，查不到按两城直线距离估；同城没有路线数据源，按单程 1 小时算。

只送出两个城市名和日期。决定之前只查这一次，不查天气、酒店和景点（选了“去”、对方也答应了才排完整行程）。
"""
import asyncio
import logging
from datetime import date, datetime, timedelta

from ..travel.api import SourceError, km_between
from .compare import Plan, hm, spell

log = logging.getLogger("myagent.invites")
EDGE = 45                 # 车站和两头之间：出门到上车、下车到地方，各留 45 分钟
LOCAL_WAY = 60
ON_SALE_DAYS = 15         # 12306 只能查最近 15 天的票
BY_RAIL_KM = 1000         # 再远就按飞机估
LOOKUP_SECONDS = 60


def _min(s: str) -> int | None:
    try:
        h, m = s.split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def _ride(row: dict) -> int | None:
    """这趟车开多久。时长没给就用到发时刻算，过了零点的加一天。"""
    if (n := _min(row.get("duration", ""))):
        return n
    a, b = _min(row.get("depart", "")), _min(row.get("arrive", ""))
    return None if a is None or b is None else (b - a) % (24 * 60)


def _price(row: dict) -> float | None:
    seats = [v for k, v in (row.get("price") or {}).items() if "无座" not in k]
    return min(seats) if seats else None


async def _trains(src, home: str, city: str, p: Plan) -> dict:
    arrive_by, back_day = p.start - EDGE, p.day + timedelta(days=p.nights)
    end = p.end.hour * 60 + p.end.minute + (24 * 60 if p.end.date() > back_day else 0)
    async with src.connected():
        go = [r for r in await src.train_search(home, city, p.day, before=hm(max(arrive_by, 0)), spread=True) if _ride(r)]
        try:
            back = [r for r in await src.train_search(city, home, back_day, after=hm(end + EDGE)) if _ride(r)] if end + EDGE < 24 * 60 else []
        except SourceError:
            back = []
    if not go:
        raise SourceError("没有可用的车次")
    fit = [r for r in go if _min(r["depart"]) + _ride(r) <= arrive_by]
    out = max(fit, key=lambda r: _min(r["depart"])) if fit else min(go, key=_ride)
    ret = min(back, key=lambda r: _min(r["depart"]) + _ride(r)) if back else None
    ride = max(_ride(out), _ride(ret) if ret else 0)
    text = f"去程 {out['code']} {out['depart']}→{out['arrive']}" if fit else f"没有 {hm(p.start)} 前能赶到的车次，最快的 {out['code']} 要 {spell(_ride(out))}"
    text += f"，回程 {ret['code']} {ret['depart']}→{ret['arrive']}" if ret else "，回程没查到当晚的车次"
    prices = [_price(r) for r in (out, ret) if r]
    if ret and all(prices):
        text += f"，车票往返约 {sum(prices):.0f} 元起"
    exact = {}
    if fit:
        exact["leave_at"] = p._at(p.day, _min(out["depart"]) - EDGE)
    if ret:
        exact["home_at"] = p._at(back_day, _min(ret["depart"]) + _ride(ret) + EDGE)
    return {"minutes": ride + 2 * EDGE, "text": text + f"（12306 查询那一刻的数据；车站两头各留 {EDGE} 分钟）", "kind": "车次", "exact": exact}


async def look_up(src, home: str, city: str, p: Plan, today: date, *, local: bool) -> dict:
    """→ {minutes 单程门到门, text 给人看的一句, kind 车次 / 估算 / 假设, exact 按真实车次的出门和到家时间}"""
    if local:
        return {"minutes": LOCAL_WAY, "text": "同城，单程按 1 小时算", "kind": "假设", "exact": {}}
    why = "没有联网的数据源"
    if src is not None:
        try:
            if (p.day - today).days < ON_SALE_DAYS:
                return await asyncio.wait_for(_trains(src, home, city, p), LOOKUP_SECONDS)
            why = f"12306 只能查 {ON_SALE_DAYS} 天内的票"
        except SourceError as e:
            why = str(e)[:80]
        except Exception as e:                    # MCP 子进程没起来、超时：换估算，不能让整张卡片出不来
            log.warning("train lookup failed: %r", e)
            why = f"12306 没有回应（{type(e).__name__}）"
        try:
            km = await asyncio.wait_for(km_between(src, home, city), LOOKUP_SECONDS)
            rail = km <= BY_RAIL_KM
            n = round((2 * EDGE + 20 + km * 1.25 / 200 * 60 if rail else 240 + km / 720 * 60) / 10) * 10
            return {"minutes": n, "text": f"单程门到门约 {spell(n)}（没查到车次：{why}；按直线距离 {km:.0f} 公里、"
                                          f"{'坐高铁' if rail else '坐飞机'}估的）", "kind": "估算", "exact": {}}
        except Exception as e:
            log.info("distance lookup failed: %r", e)
    return {"minutes": 270, "text": f"路上时间没查到（{why}），先按单程 {spell(270)} 算", "kind": "假设", "exact": {}}


def build(day: date, start: int, hours: float | None, nights: int, way: int, tz) -> Plan:
    return Plan(day, start, hours or 0, nights, way, tz)


def settle(p: Plan, way: dict, now: datetime, *, local: bool, assumed_start: bool) -> tuple[Plan, dict]:
    """把路上时间放进去；当天来回赶不及就按住一晚算。→ (去法, 多出来的假设)"""
    notes = {}
    q = p.moved(way=way["minutes"], **way["exact"])
    if not q.nights and not local and not q.fits_one_day():
        q = p.moved(way=way["minutes"], nights=1)
        notes["nights"] = "当天来回赶不及，按住一晚算"
    if q.nights and q.leave < q._at(q.day, 6 * 60):         # 天没亮就要出门：改成八点出门，晚点到
        q = q.moved(start=8 * 60 + q.way)
        notes["start"] = "太远，按早上八点出门算"
    if assumed_start and q.day == now.date() and q.leave < now:     # 今天约今天，又没说几点：从现在出门算起
        start = -(-(now.hour * 60 + now.minute + 15 + q.way) // 30) * 30
        if start <= 20 * 60:
            q = q.moved(start=start)
    return q, notes
