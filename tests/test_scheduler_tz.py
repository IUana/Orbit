"""调度时区回归测试（离线）。

用户本机系统时区是 UTC-8，但作息与定时提醒按 UTC+8（Asia/Shanghai / PA_SCHED_TZ）。
这里用「时钟返回 UTC-8 的 aware datetime」模拟本机时区，验证 scheduler 的
daily / weekly / once 都按调度时区解析，而不是跟着系统本地时区走。
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from myagent.personal.clock import (
    FakeClock, SCHED_TZ_ENV, describe_sched_zone, sched_zone,
)
from myagent.personal.scheduler import Job, Scheduler, first_run, next_after, parse_once

UTC = timezone.utc
UTC8 = timezone(timedelta(hours=8), "UTC+8")
UTC_MINUS8 = timezone(timedelta(hours=-8), "UTC-8")


def shanghai():
    """测试里优先用真实 tz database；Windows 缺 tzdata 时用固定 +8（与实现回退一致）。"""
    try:
        return ZoneInfo("Asia/Shanghai")
    except Exception:  # pragma: no cover - 仅在没装 tzdata 的环境走到
        return UTC8


def as_utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def test_daily_2100_uses_sched_tz_not_local_utc_minus8():
    # 本机（时钟）在 UTC-8：2026-12-07 12:00-08 == 2026-12-08 04:00+08
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC_MINUS8)
    job = Job(name="晚间提醒", prompt="", kind="daily", at="21:00")

    ts = first_run(job, now, shanghai())

    # 21:00 +08 == 当日 13:00Z；若错误地按本机 UTC-8 算会是 2026-12-08 05:00Z
    assert as_utc(ts) == datetime(2026, 12, 8, 13, 0, tzinfo=UTC)
    # next_after 与 first_run 必须一致
    assert as_utc(next_after(job, now, shanghai()).timestamp()) == datetime(2026, 12, 8, 13, 0, tzinfo=UTC)


def test_once_parses_in_sched_tz():
    tz = shanghai()
    job = Job(name="一次性", prompt="", kind="once", at="2026-12-08T20:00")
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC_MINUS8)

    parsed = parse_once(job.at, tz)
    assert parsed.utcoffset() == timedelta(hours=8)
    ts = first_run(job, now, tz)

    # 20:00 +08 == 2026-12-08 12:00Z
    assert as_utc(ts) == datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def test_weekly_days_at_in_sched_tz():
    tz = shanghai()
    # 2026-12-07 08:00+08 是周一
    now = datetime(2026, 12, 7, 8, 0, tzinfo=tz)

    tuesday = Job(name="周二", prompt="", kind="weekly", at="21:00", days=[1])
    ts = first_run(tuesday, now, tz)
    got = as_utc(ts)
    assert got == datetime(2026, 12, 8, 13, 0, tzinfo=UTC)   # 周二 21:00+08
    assert got.astimezone(tz).weekday() == 1
    assert got.astimezone(tz).strftime("%H:%M") == "21:00"

    monday = Job(name="周一", prompt="", kind="weekly", at="09:00", days=[0])
    ts2 = first_run(monday, now, tz)
    got2 = as_utc(ts2)
    assert got2 == datetime(2026, 12, 7, 1, 0, tzinfo=UTC)    # 周一 09:00+08
    assert got2.astimezone(tz).weekday() == 0


def test_sched_zone_falls_back_to_fixed_utc8(monkeypatch):
    # 解析不了时区时只能退固定 +8，绝不能退回本机 UTC-8
    monkeypatch.setenv(SCHED_TZ_ENV, "Not/AZone")
    tz = sched_zone()
    assert tz.utcoffset(datetime(2026, 12, 8, 12, 0)) == timedelta(hours=8)


def test_sched_zone_default_is_utc8(monkeypatch):
    monkeypatch.delenv(SCHED_TZ_ENV, raising=False)
    tz = sched_zone()
    assert tz.utcoffset(datetime(2026, 12, 8, 12, 0)) == timedelta(hours=8)


def test_describe_sched_zone_mentions_cron_and_tz():
    text = describe_sched_zone(shanghai())
    assert text.startswith("cron scheduler tz = ")
    assert "UTC+8" in text
    assert "local = " in text


def test_persisted_job_recomputes_from_literal_not_stored_timestamp(tmp_path):
    tz = shanghai()
    path = tmp_path / "cron.json"
    clock = FakeClock(datetime(2026, 12, 7, 12, 0, tzinfo=UTC_MINUS8))

    sched = Scheduler(path, clock, on_due=_noop, tz=tz)
    job = sched.add(Job(name="晚间", prompt="", kind="daily", at="21:00"))
    assert as_utc(job.next_run) == datetime(2026, 12, 8, 13, 0, tzinfo=UTC)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw[0]["next_run"], float)   # 持久化的是绝对时间戳
    assert raw[0]["at"] == "21:00"                 # 同时保留字面时间

    # 模拟重启：换一个时钟（UTC-8）重新加载，next_run 由 at + 调度时区重算
    clock2 = FakeClock(datetime(2026, 12, 9, 12, 0, tzinfo=UTC_MINUS8))
    sched2 = Scheduler(path, clock2, on_due=_noop, tz=tz)
    job2 = sched2.jobs[job.id]
    assert as_utc(job2.next_run) == datetime(2026, 12, 10, 13, 0, tzinfo=UTC)


def test_tick_reschedules_in_scheduler_tz(tmp_path):
    """tick 重排下一次时必须用 Scheduler 自己的 tz，而不是重新读默认 PA_SCHED_TZ。"""
    plus5 = timezone(timedelta(hours=5), "UTC+5")
    clock = FakeClock(datetime(2026, 12, 8, 21, 0, 30, tzinfo=plus5))
    fired = []

    async def on_due(job):
        fired.append(job.name)

    sched = Scheduler(tmp_path / "cron.json", clock, on_due=on_due, tz=plus5)
    job = sched.add(Job(name="晚间", prompt="", kind="daily", at="21:00"))
    job.next_run = clock.time() - 1   # 造一个已到点的任务
    clock.set(datetime(2026, 12, 8, 21, 0, 30, tzinfo=plus5))

    asyncio.run(sched.tick())

    assert fired == ["晚间"]
    # +5 时区的次日 21:00 == 2026-12-09 16:00Z
    assert as_utc(job.next_run) == datetime(2026, 12, 9, 16, 0, tzinfo=UTC)


async def _noop(job):
    return None


# ---------------- 2026-12-07：全系统统一用户时区（不只调度器） ----------------

def test_clock_and_fmt_time_use_user_tz_not_system_tz():
    """真实数据里发现：北京 12-08 07:32 发的早报被记成 12-07。根因是 Clock.now() 用了系统时区（UTC-8）。"""
    from myagent.personal.clock import Clock, fmt_time
    tz = shanghai()
    assert Clock().now().utcoffset() == timedelta(hours=8)
    # 带 UTC-8 的 FakeClock 会换算到用户时区：同一瞬间，日期变成北京的 12-08
    clock = FakeClock(datetime(2026, 12, 7, 15, 30, tzinfo=UTC_MINUS8))
    assert clock.now().strftime("%Y-%m-%d %H:%M") == "2026-12-08 07:30"
    # 时间戳给模型看时也按用户时区
    ts = datetime(2026, 12, 8, 7, 30, tzinfo=tz).timestamp()
    assert fmt_time(ts) == "2026-12-08 07:30 周二"


def test_morning_and_evening_share_the_same_user_date(tmp_path):
    """早报（北京 07:30）和晚间打卡（北京 21:30）必须落在同一个日期上，打卡才找得到当天计划。"""
    from helpers import make_gateway
    from myagent.llm import FakeLLM
    from myagent.personal.daily.sources.calendar import compute_free_blocks

    # 本机墙钟是 UTC-8 的 12-07 15:30，也就是北京 12-08 07:30
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=datetime(2026, 12, 7, 15, 30, tzinfo=UTC_MINUS8))
    gw.llm = FakeLLM(completions=lambda msgs: '{"highlights": []}' if "JSON" in msgs[-1]["content"] else "按计划推进。")
    gw.daily_fetcher = lambda cfg, clk: {"raw_items": [], "cal_info": {"free_hours": 6.0, "max_block_hours": 3.0, "events": []}}
    memory.store.set_block("current_focus", "复习 Dual LLM", actor="user")

    assert asyncio.run(gw.run_morning_brief()) is not None
    assert memory.store.get_brief("2026-12-08", "morning") is not None
    assert memory.store.get_brief("2026-12-07", "morning") is None

    clock.set(datetime(2026, 12, 8, 5, 30, tzinfo=UTC_MINUS8))   # 北京 12-08 21:30
    evening = asyncio.run(gw.run_evening_checkin())
    assert evening["date"] == "2026-12-08"
    assert "今日早报计划回顾" in evening["text"]

    # 不传 tz 时，空闲时段按用户时区的钟点算
    ev_start = datetime(2026, 12, 8, 9, 0, tzinfo=shanghai()).timestamp()
    free = compute_free_blocks([{"start_ts": ev_start, "end_ts": ev_start + 3600}], datetime(2026, 12, 8).date())
    assert "10:00" in str(free["free_slots"]) and "17:00" not in str(free["free_slots"])
