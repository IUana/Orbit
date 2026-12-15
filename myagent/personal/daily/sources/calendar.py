"""ICS 只读日历解析与空闲时间块计算（D18 / D31，纯标准库实现）。

重复事件（2026-12-07 补）：学生日历里大部分是每周的课和例会，只认第一次出现会把空闲时段算得完全不对。
这里用标准库实现 RRULE 的常用子集：FREQ=DAILY / WEEKLY / MONTHLY / YEARLY，INTERVAL、COUNT、UNTIL、
BYDAY（WEEKLY 的星期列表；MONTHLY 的“第 n 个星期几”，如 2TU、-1FR）、BYMONTHDAY，
外加 EXDATE（删掉某几次）和 RECURRENCE-ID（单次改期 / 取消）。
不支持的规则（BYSETPOS、HOURLY 等）只保留第一次，不猜。
重复实例按事件自己的时区（TZID）逐次生成墙钟时间再换算，这样夏令时切换前后的课时间不会漂。
"""
import asyncio
import inspect
import logging
import re
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ...clock import sched_zone

log = logging.getLogger("myagent.daily.calendar")

_UNFOLD = re.compile(r"\r?\n[ \t]")
_DUR = re.compile(r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")
_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_BYDAY = re.compile(r"^([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)$")
# Outlook / Exchange 导出的 TZID 常是 Windows 时区名，ZoneInfo 不认识：常见的几个做映射，其余回退用户时区
_WINDOWS_TZ = {
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Singapore Standard Time": "Asia/Singapore",
    "Pacific Standard Time": "America/Los_Angeles",
    "Pacific Standard Time (Mexico)": "America/Tijuana",
    "Eastern Standard Time": "America/New_York",
    "GMT Standard Time": "Europe/London",
    "W. Europe Standard Time": "Europe/Berlin",
    "UTC": "UTC",
}
MAX_ITERATIONS = 20000   # 每个重复事件最多展开这么多次，防止异常规则拖垮早报


def _local_tz(tz=None):
    return tz or sched_zone()   # 不传 tz 时按用户时区，不用系统本地时区


def _unfold_lines(text: str) -> list[str]:
    return _UNFOLD.sub("", text).replace("\r\n", "\n").split("\n")


def _source_tz(raw_key: str, fallback):
    for param in raw_key.split(";")[1:]:
        if param.upper().startswith("TZID="):
            name = param.split("=", 1)[1].strip().strip('"')
            try:
                return ZoneInfo(_WINDOWS_TZ.get(name, name))
            except Exception:
                return fallback
    return fallback


def _parse_dt(raw_key: str, raw_val: str, tz, *, convert: bool = True) -> tuple[datetime | None, bool]:
    """返回 (时间, 是否全天)。convert=False 时保留事件自己的时区（展开重复规则要用墙钟时间）。"""
    val = raw_val.strip()
    src = _source_tz(raw_key, tz)
    if re.fullmatch(r"\d{8}", val):
        d = datetime.strptime(val, "%Y%m%d").date()
        return datetime.combine(d, time(0, 0), tzinfo=tz), True   # 全天事件按本地日历日理解
    if val.endswith("Z"):
        try:
            dt = datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None, False
        return (dt.astimezone(tz) if convert else dt), False
    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M"):
        try:
            dt = datetime.strptime(val, fmt).replace(tzinfo=src)
        except ValueError:
            continue
        return (dt.astimezone(tz) if convert else dt), False
    return None, False


def _parse_duration(val: str) -> timedelta:
    m = _DUR.match(val.strip())
    if not m:
        return timedelta(hours=1)
    weeks, days, hrs, mins, secs = (int(x or 0) for x in m.groups())
    return timedelta(weeks=weeks, days=days, hours=hrs, minutes=mins, seconds=secs)


def _parse_rrule(val: str) -> dict:
    out: dict = {}
    for part in val.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip().upper()] = v.strip()
    return out


def _add_months(year: int, month: int, n: int) -> tuple[int, int]:
    idx = year * 12 + (month - 1) + n
    return idx // 12, idx % 12 + 1


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date | None:
    """当月第 n 个星期几（n<0 表示倒数）；不存在返回 None。"""
    if n > 0:
        first = date(year, month, 1)
        d = first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    else:
        ny, nm = _add_months(year, month, 1)
        last = date(ny, nm, 1) - timedelta(days=1)
        d = last - timedelta(days=(last.weekday() - weekday) % 7 + 7 * (-n - 1))
    return d if d.month == month else None


def _candidate_dates(rule: dict, start: date):
    """按时间顺序产出重复规则的候选日期（还没应用 COUNT / UNTIL / EXDATE）。不支持的规则返回 None。"""
    freq = rule.get("FREQ", "").upper()
    try:
        interval = max(1, int(rule.get("INTERVAL", "1") or 1))
    except ValueError:
        return None
    if "BYSETPOS" in rule or freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return None
    bydays = [m.groups() for m in (_BYDAY.match(x.strip().upper()) for x in rule.get("BYDAY", "").split(",") if x.strip()) if m]
    bymonthday = [int(x) for x in rule.get("BYMONTHDAY", "").split(",") if x.strip().lstrip("-").isdigit()]

    def gen():
        k = 0
        while True:
            if freq == "DAILY":
                yield start + timedelta(days=k * interval)
            elif freq == "WEEKLY":
                week0 = start - timedelta(days=start.weekday()) + timedelta(weeks=k * interval)
                for wd in sorted({_WEEKDAYS[w] for _, w in bydays}) or [start.weekday()]:
                    d = week0 + timedelta(days=wd)
                    if d >= start:
                        yield d
            elif freq == "MONTHLY":
                y, m = _add_months(start.year, start.month, k * interval)
                days: list[date] = []
                if bydays:
                    for n, w in bydays:
                        if n:   # 2TU / -1FR
                            d = _nth_weekday(y, m, _WEEKDAYS[w], int(n))
                            if d:
                                days.append(d)
                        else:   # 不带序号：当月每个该星期几
                            d = _nth_weekday(y, m, _WEEKDAYS[w], 1)
                            while d and d.month == m:
                                days.append(d)
                                d += timedelta(days=7)
                else:
                    for md in (bymonthday or [start.day]):
                        try:
                            if md > 0:
                                days.append(date(y, m, md))
                            else:
                                ny, nm = _add_months(y, m, 1)
                                days.append(date(ny, nm, 1) + timedelta(days=md))
                        except ValueError:   # 2 月 30 号之类：这个月跳过
                            pass
                for d in sorted(set(days)):
                    if d >= start:
                        yield d
            else:  # YEARLY：同月同日
                try:
                    yield start.replace(year=start.year + k * interval)
                except ValueError:   # 2 月 29 日遇到平年
                    pass
            k += 1
    return gen()


def _read_vevents(ics_text: str) -> list[dict]:
    """把每个 VEVENT 读成属性字典；EXDATE 可能多行，收集成列表；VALARM 等嵌套组件整段跳过
    （否则提醒里的 SUMMARY / DESCRIPTION 会覆盖事件本身的标题）。"""
    events: list[dict] = []
    cur: dict | None = None
    nested = 0
    for line in _unfold_lines(ics_text):
        s = line.strip()
        if s == "BEGIN:VEVENT":
            cur, nested = {"EXDATE": []}, 0
            continue
        if cur is None:
            continue
        if s == "END:VEVENT":
            events.append(cur)
            cur = None
            continue
        if s.startswith("BEGIN:"):
            nested += 1
            continue
        if s.startswith("END:"):
            nested = max(0, nested - 1)
            continue
        if nested or ":" not in line:
            continue
        key_part, val_part = line.split(":", 1)
        base = key_part.split(";", 1)[0].upper()
        if base == "EXDATE":
            cur["EXDATE"].append((key_part, val_part))
        else:
            cur[base] = val_part
            cur[f"_{base}_key"] = key_part
    return events


def _instant_key(dt: datetime, all_day: bool):
    return dt.date() if all_day else round(dt.timestamp())


def parse_ics(ics_text: str, target_date: date, *, tz=None) -> list[dict]:
    """解析 VCALENDAR 中的 VEVENT（含重复事件），返回落在 target_date 当天、按开始时间排序的日程。"""
    local_tz = _local_tz(tz)
    day_start = datetime.combine(target_date, time(0, 0), tzinfo=local_tz)
    day_end = day_start + timedelta(days=1)
    vevents = _read_vevents(ics_text)

    # RECURRENCE-ID：某个 UID 的某一次被单独改期或取消，主规则展开时要跳过那一次
    overridden: dict[str, set] = {}
    for ev in vevents:
        if "RECURRENCE-ID" in ev:
            rid, rid_all_day = _parse_dt(ev.get("_RECURRENCE-ID_key", "RECURRENCE-ID"), ev["RECURRENCE-ID"], local_tz)
            if rid is not None:
                overridden.setdefault(ev.get("UID", ""), set()).add(_instant_key(rid, rid_all_day))

    out: list[dict] = []
    for ev in vevents:
        if ev.get("STATUS", "").strip().upper() == "CANCELLED":
            continue
        start_key = ev.get("_DTSTART_key", "DTSTART")
        dt_start, all_day = _parse_dt(start_key, ev.get("DTSTART", ""), local_tz)
        if dt_start is None:
            continue
        if "DTEND" in ev:
            dt_end, _ = _parse_dt(ev.get("_DTEND_key", "DTEND"), ev["DTEND"], local_tz)
            duration = (dt_end - dt_start) if dt_end is not None and dt_end > dt_start else timedelta(hours=1)
        elif "DURATION" in ev:
            duration = _parse_duration(ev["DURATION"])
        else:
            duration = timedelta(days=1) if all_day else timedelta(hours=1)

        summary = ev.get("SUMMARY", "（无标题日程）").replace("\\n", " ").replace("\\,", ",").replace("\\;", ";")
        uid = ev.get("UID") or f"ics:{dt_start.isoformat()}:{summary[:24]}"
        rule = _parse_rrule(ev["RRULE"]) if "RRULE" in ev and "RECURRENCE-ID" not in ev else None

        def emit(s: datetime, ext_id: str):
            e = s + duration
            if e > day_start and s < day_end:
                out.append({
                    "source": "cal", "ext_id": ext_id, "title": summary,
                    "start": s.isoformat(), "end": e.isoformat(),
                    "start_ts": s.timestamp(), "end_ts": e.timestamp(),
                    "hours": round(max(0.0, duration.total_seconds() / 3600.0), 2),
                    "all_day": all_day,
                })

        dates = _candidate_dates(rule, dt_start.date()) if rule else None
        if rule and dates is None:
            log.info("ICS 事件 %s 的重复规则不受支持（%s），只按第一次处理", uid, ev.get("RRULE"))
        if dates is None:
            emit(dt_start, uid)
            continue

        # 展开用事件自己的时区和墙钟时间（convert=False），再换算到本地
        src_start, _ = _parse_dt(start_key, ev["DTSTART"], local_tz, convert=False)
        until = None
        if "UNTIL" in rule:
            until, _ = _parse_dt("UNTIL", rule["UNTIL"], local_tz)
            if until is not None and re.fullmatch(r"\d{8}", rule["UNTIL"].strip()):
                until = until + timedelta(days=1) - timedelta(seconds=1)   # 只给日期时包含当天
        count_limit = int(rule["COUNT"]) if rule.get("COUNT", "").isdigit() else None
        excluded = set(overridden.get(uid, set()))
        for key_part, val_part in ev["EXDATE"]:
            for v in val_part.split(","):
                xd, x_all_day = _parse_dt(key_part, v, local_tz)
                if xd is not None:
                    excluded.add(_instant_key(xd, all_day or x_all_day))
        last_relevant = target_date + timedelta(days=1)
        earliest_relevant = target_date - timedelta(days=duration.days + 1)

        n = 0
        for i, d in enumerate(dates):
            if i >= MAX_ITERATIONS or d > last_relevant:
                break
            if all_day:
                occ = datetime.combine(d, time(0, 0), tzinfo=local_tz)
            else:
                occ = datetime.combine(d, src_start.timetz()).astimezone(local_tz)
            if until is not None and occ > until:
                break
            n += 1   # COUNT 按规则生成的次数算，EXDATE 删掉的也计入（RFC 5545 §3.3.10）
            if count_limit is not None and n > count_limit:
                break
            if d < earliest_relevant or _instant_key(occ, all_day) in excluded:
                continue
            emit(occ, f"{uid}@{occ.date().isoformat()}")

    out.sort(key=lambda e: e["start_ts"])
    return out


def compute_free_blocks(
    events: list[dict],
    target_date: date,
    *,
    day_start_hour: int = 8,
    day_end_hour: int = 22,
    tz=None,
) -> dict:
    """在当天活跃窗口内扣除日程占用，算出总空闲时长、最大连续空闲块与可用时段。"""
    local_tz = _local_tz(tz)
    win_start = datetime.combine(target_date, time(day_start_hour, 0), tzinfo=local_tz).timestamp()
    win_end = datetime.combine(target_date, time(day_end_hour, 0), tzinfo=local_tz).timestamp()

    busy_intervals: list[tuple[float, float]] = []
    for ev in events:
        if ev.get("all_day"):
            continue
        s = max(win_start, float(ev["start_ts"]))
        e = min(win_end, float(ev["end_ts"]))
        if e > s:
            busy_intervals.append((s, e))

    busy_intervals.sort()
    merged: list[list[float]] = []
    for s, e in busy_intervals:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])

    free_slots: list[tuple[str, str]] = []
    free_durations: list[float] = []
    cursor = win_start
    for s, e in merged:
        if s > cursor:
            free_durations.append((s - cursor) / 3600.0)
            free_slots.append((
                datetime.fromtimestamp(cursor, tz=local_tz).strftime("%H:%M"),
                datetime.fromtimestamp(s, tz=local_tz).strftime("%H:%M"),
            ))
        cursor = max(cursor, e)
    if cursor < win_end:
        free_durations.append((win_end - cursor) / 3600.0)
        free_slots.append((
            datetime.fromtimestamp(cursor, tz=local_tz).strftime("%H:%M"),
            datetime.fromtimestamp(win_end, tz=local_tz).strftime("%H:%M"),
        ))

    busy_hours = sum((e - s) / 3600.0 for s, e in merged)
    free_hours = sum(free_durations)
    max_block_hours = max(free_durations) if free_durations else 0.0
    return {
        "busy_hours": round(busy_hours, 2),
        "free_hours": round(free_hours, 2),
        "max_block_hours": round(max_block_hours, 2),
        "free_slots": free_slots,
        "events": events,
    }


def _urlopen_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


async def fetch_calendars(urls: list[str], target_date: date, *, tz=None, fetcher=None) -> dict:
    """拉取全部 ICS 订阅链接并合并计算当天日程与空闲块。"""
    all_events: list[dict] = []
    for url in urls:
        if fetcher is None:
            ics_text = await asyncio.to_thread(_urlopen_text, url)
        else:
            res = fetcher(url)
            ics_text = await res if inspect.isawaitable(res) else res
            if isinstance(ics_text, bytes):
                ics_text = ics_text.decode("utf-8", errors="replace")
        all_events.extend(parse_ics(ics_text, target_date, tz=tz))
    all_events.sort(key=lambda e: e["start_ts"])
    return compute_free_blocks(all_events, target_date, tz=tz)
