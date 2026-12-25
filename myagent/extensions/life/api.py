"""给别的扩展用的日历读取（在清单的 requires 里写上 life 才能用）。"""
from .calendar import fetch_ics_texts, parse_ics

__all__ = ["calendar_urls", "calendar_texts", "parse_ics"]


def calendar_urls(orbit) -> list[str]:
    """用户订阅的日历链接。日历关掉就当没有订阅。链接本身就是凭证，不能带出网关。"""
    return [u.strip() for u in orbit.setting("CAL_ICS_URLS").split(";") if u.strip()] if orbit.switch("calendar") else []


async def calendar_texts(orbit) -> list[str]:
    """用户订阅的日历原文，只在内存里用。读不了就抛，由调用方决定怎么说。"""
    return await fetch_ics_texts(calendar_urls(orbit), orbit.opts.get("cal_fetcher"))
