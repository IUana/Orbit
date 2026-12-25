"""“我的画像”页里的一周日历（D76）：每天的忙碌区间和晚上最长的空档。只给起止时间，标题和地点不出网关（⑦）。"""
from datetime import date, datetime, time, timedelta

from .calendar import parse_ics

WEEK_DAYS = 7
EVENING_FROM = "18:00"
MIN_SLOT = 15                     # 短于 15 分钟的空档不算空档


def _hour(ts: float, day_start: datetime) -> float:
    return round(min(max((ts - day_start.timestamp()) / 3600, 0.0), 24.0), 3)


def _hhmm(text: str) -> float:
    hh, mm = text.split(":")
    return int(hh) + int(mm) / 60


def longest_free(busy: list[list[float]], start: float, end: float) -> list[float] | None:
    """[start, end) 里最长的一段空闲；busy 是已合并、排好序的小时区间。一样长取早的。"""
    best, t = None, start
    for a, b in [*busy, [end, end]]:
        a = min(a, end)
        if a - t >= MIN_SLOT / 60 and (best is None or a - t > best[1] - best[0] + 1e-9):
            best = [round(t, 3), round(a, 3)]
        t = max(t, b)
    return best


def week_calendar(ics_texts: list[str], now: datetime, *, quiet=("23:00", "08:00"), days: int = WEEK_DAYS) -> list[dict]:
    """从今天起一周：每天的忙碌区间（小时数）和晚上最长的空档。标题、地点不返回；全天日程只给个数，不当作没空。"""
    q = _hhmm(quiet[0])
    evening = _hhmm(EVENING_FROM)
    night = q if q > evening else 24.0            # 安静时段从半夜之后开始（比如 00:30）时，算到 24 点
    out = []
    for i in range(days):
        d: date = now.date() + timedelta(days=i)
        start = datetime.combine(d, time(0, 0), tzinfo=now.tzinfo)
        merged, all_day = [], 0
        events = [ev for text in ics_texts for ev in parse_ics(text, d, tz=now.tzinfo)]
        for ev in sorted(events, key=lambda e: e["start_ts"]):
            if ev.get("all_day"):
                all_day += 1
                continue
            a, b = _hour(float(ev["start_ts"]), start), _hour(float(ev["end_ts"]), start)
            if b <= a:
                continue
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        t0 = max(evening, now.hour + now.minute / 60) if i == 0 else evening
        out.append({"date": d.isoformat(), "weekday": d.weekday(), "busy": merged, "all_day": all_day,
                    "slot": longest_free(merged, t0, night)})
    return out
