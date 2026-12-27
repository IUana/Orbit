"""给别的扩展用的出行能力（在清单的 requires 里写上 travel 才能用）：查已有行程、车次、两地距离，排一份去见人的行程。

都不订票。排好的行程只是预览，和 /trip 出的一样，用户点了确认才存。
"""
import math
from datetime import date, time

from . import Travel, trips
from .mcp_client import load_specs
from .travel_sources import SourceError, TravelSources
from .trips import discard_preview, of_plan, overlapping_trips, pending_of, preview_card

__all__ = ["SourceError", "discard_preview", "home_city", "km_between", "of_plan", "overlapping_trips", "pending_of", "plan_visit", "preview_card", "sources"]


def home_city(orbit) -> str:
    """用户的常住城市，没填就是空的。"""
    return orbit.setting("PA_HOME_CITY").strip()


def sources(orbit) -> TravelSources | None:
    """只读数据源：12306 和地理编码。不是真的网关（测试、评测）又没给假的，就没有。"""
    return orbit.opts.get("sources") or (TravelSources.default(orbit.home, load_specs(orbit.home / "mcp.toml")) if orbit.online else None)


async def plan_visit(orbit, *, city: str, start: date, nights: int, leave: time, purpose: str, meet: dict,
                     return_window: tuple[str, str] | None = None, replaces: str | None = None, live: bool = True) -> dict:
    """去见人的行程：时间已经约好了，围着它排。→ 行程预览 {preview_id, params, markdown, card}，还没有存成行程。
    meet：{date, start, end（可以是 None）, leave_after 去程最早几点发车, arrive_by 最晚几点到站}。live：把查询进度转给发起这一轮的渠道；在后台跑的时候关掉。"""
    t = Travel(orbit)
    if not live:
        t.planner.on_event = None
    p = trips.validate({"start": start, "days": nights + 1, "place": city, "purpose": purpose, "depart": leave, "origin": home_city(orbit) or None,
                        "budget": None, "return_window": return_window, "hotel_tier": None, "notes": [], "meet": meet},
                       orbit.clock.now().date())
    return await t.draft(p, [], replaces=replaces)


async def km_between(src: TravelSources, a: str, b: str) -> float:
    """两座城市的直线距离（公里）。只把城市名送去查坐标。"""
    p, q = await src.geocode(a), await src.geocode(b)
    la, lb = math.radians(p["lat"]), math.radians(q["lat"])
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin(math.radians(q["lon"] - p["lon"]) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))
