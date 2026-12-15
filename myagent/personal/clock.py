"""可注入的时钟。cron、会话重置、记忆的 recency 和 LongMemEval 的时间推理题都要控制“现在几点”。

**用户时区**（PA_SCHED_TZ，默认 Asia/Shanghai）是全系统唯一的时间基准：cron 的 at=HH:MM、
早报 / 打卡的“今天”、日历空闲时段、召回块里给模型看的时间、会话的 04:00 重置都按它算，与本机系统时区无关。
用户本机在 UTC-8 但作息在 UTC+8，只要有一处用了 datetime.now().astimezone()，就会出现
“早报记成昨天、晚间打卡找不到当天计划、日历显示昨天的日程”这类错位（2026-12-07 在真实数据里发现）。
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = "一二三四五六日"

log = logging.getLogger("myagent.clock")

SCHED_TZ_ENV = "PA_SCHED_TZ"
DEFAULT_SCHED_TZ = "Asia/Shanghai"
_UTC8 = timezone(timedelta(hours=8), "UTC+8")   # 找不到 tz database 时的兜底：固定 +8，绝不用系统本地时区


def sched_zone(name: str | None = None) -> tzinfo:
    """调度时区。优先 ZoneInfo(PA_SCHED_TZ)，取不到时回退固定 UTC+8。

    Windows 没有系统 tz database，ZoneInfo 依赖 `tzdata` 包；没装时 zoneinfo 会抛
    ZoneInfoNotFoundError。此时宁可退化成固定 +8，也不能悄悄用系统本地时区——
    否则用户设的“21:00”又会变成本机墙钟的 21:00。
    """
    key = (name or os.environ.get(SCHED_TZ_ENV) or DEFAULT_SCHED_TZ).strip() or DEFAULT_SCHED_TZ
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        log.warning("调度时区 %s 解析失败（Windows 上通常是没装 tzdata），回退固定 UTC+8", key)
        return _UTC8


def tz_name(tz: tzinfo | None) -> str:
    """时区的人类可读名字：ZoneInfo 用 key，固定 offset 用 `UTC+8`。"""
    if tz is None:
        return "?"
    return getattr(tz, "key", None) or str(tz)


def tz_offset_label(tz: tzinfo, at: datetime | None = None) -> str:
    """当前（或指定时刻）的偏移标签：UTC+8 / UTC-8 / UTC+5:30。"""
    own = at.astimezone(tz) if at else datetime.now(tz)
    off = own.utcoffset() or timedelta(0)
    total = int(off.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    hours, minutes = divmod(total // 60, 60)
    return f"UTC{sign}{hours}" + (f":{minutes:02d}" if minutes else "")


def describe_sched_zone(tz: tzinfo | None = None) -> str:
    """启动日志用的一行：调度时区 + 本机时区，方便以后排查“为什么提醒时间不对”。"""
    sched = tz or sched_zone()
    local = datetime.now().astimezone()
    return (f"cron scheduler tz = {tz_name(sched)} ({tz_offset_label(sched)}), "
            f"local = {tz_name(local.tzinfo)} ({tz_offset_label(local.tzinfo)})")


class Clock:
    """真实时钟：now() 永远带用户时区，不用系统本地时区。"""

    def __init__(self, tz: tzinfo | None = None):
        self.tz = tz or sched_zone()

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def time(self) -> float:
        return self.now().timestamp()

    async def sleep(self, seconds: float):
        await asyncio.sleep(seconds)


class FakeClock(Clock):
    """测试时钟，行为和真实 Clock 一致：now() 永远是用户时区。
    不带 tzinfo 的时间按用户时区解读；带了别的时区（比如模拟本机 UTC-8）就换算到用户时区，瞬间不变。"""

    def __init__(self, start: datetime):
        self.tz = sched_zone()
        self._now = self._norm(start)

    def _norm(self, when: datetime) -> datetime:
        return when.astimezone(self.tz) if when.tzinfo else when.replace(tzinfo=self.tz)

    def now(self) -> datetime:
        return self._now

    def set(self, when: datetime):
        self._now = self._norm(when)

    def advance(self, **delta):
        self._now += timedelta(**delta)

    async def sleep(self, seconds: float):
        self._now += timedelta(seconds=seconds)
        await asyncio.sleep(0)


def fmt_time(ts_or_dt, with_time=True) -> str:
    """给模型和用户看的时间。时间戳按用户时区换算；datetime 原样使用（由调用方的时钟决定时区）。"""
    dt = ts_or_dt if isinstance(ts_or_dt, datetime) else datetime.fromtimestamp(ts_or_dt, sched_zone())
    s = f"{dt:%Y-%m-%d}"
    return f"{s} {dt:%H:%M} 周{WEEKDAYS[dt.weekday()]}" if with_time else s


def in_window(now: datetime, start: str, end: str) -> bool:
    """now 是否落在 [start, end) 里，支持跨午夜的窗口（比如 23:00–08:00）。"""
    t = now.strftime("%H:%M")
    return start <= t < end if start <= end else (t >= start or t < end)