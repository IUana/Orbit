"""ICS 重复事件（RRULE / EXDATE / RECURRENCE-ID）离线测试。2026-12-07 补：之前只认第一次出现，每周的课全丢了。"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from myagent.personal.daily.sources.calendar import compute_free_blocks, parse_ics


def _tz():
    try:
        return ZoneInfo("Asia/Shanghai")
    except Exception:  # pragma: no cover - 没装 tzdata
        return timezone(timedelta(hours=8))


def _cal(*events: str) -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def _ev(body: str) -> str:
    return "BEGIN:VEVENT\r\n" + body.strip().replace("\n", "\r\n") + "\r\nEND:VEVENT\r\n"


# 2026-09-07 是周一。Outlook 导出的 TZID 是 Windows 时区名
CLASS = _ev("""
UID:class-1
SUMMARY:机器学习安全
DTSTART;TZID=China Standard Time:20260907T080000
DTEND;TZID=China Standard Time:20260907T094000
RRULE:FREQ=WEEKLY;BYDAY=MO,WE;UNTIL=20270115T000000Z
EXDATE;TZID=China Standard Time:20261209T080000
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:提醒
SUMMARY:这不是课程标题
TRIGGER:-PT15M
END:VALARM
""")
MOVED = _ev("""
UID:class-1
RECURRENCE-ID;TZID=China Standard Time:20261214T080000
SUMMARY:机器学习安全（调课）
DTSTART;TZID=China Standard Time:20261215T140000
DTEND;TZID=China Standard Time:20261215T154000
""")


def titles(ics, d):
    return [(e["title"], e["start"][11:16]) for e in parse_ics(ics, d, tz=_tz())]


def test_weekly_class_expands_with_exdate_override_and_valarm():
    ics = _cal(CLASS, MOVED)
    assert titles(ics, date(2026, 12, 7)) == [("机器学习安全", "08:00")]     # 周一
    assert titles(ics, date(2026, 12, 8)) == []                              # 周二没课
    assert titles(ics, date(2026, 12, 9)) == []                              # 周三被 EXDATE 删掉
    assert titles(ics, date(2026, 12, 14)) == []                             # 周一这次被调走
    assert titles(ics, date(2026, 12, 15)) == [("机器学习安全（调课）", "14:00")]
    assert titles(ics, date(2026, 12, 16)) == [("机器学习安全", "08:00")]
    assert titles(ics, date(2027, 1, 18)) == []                              # UNTIL 之后
    # 每次实例的 ext_id 不同，早报去重不会把它们当成同一条
    ids = {e["ext_id"] for d in (date(2026, 12, 7), date(2026, 12, 16)) for e in parse_ics(ics, d, tz=_tz())}
    assert len(ids) == 2


def test_count_interval_monthly_nth_weekday_and_yearly_all_day():
    ics = _cal(
        _ev("UID:d\nSUMMARY:晨跑\nDTSTART:20261201T070000\nDURATION:PT30M\nRRULE:FREQ=DAILY;COUNT=3"),
        _ev("UID:w2\nSUMMARY:双周组会\nDTSTART:20261201T190000\nDTEND:20261201T200000\nRRULE:FREQ=WEEKLY;INTERVAL=2"),
        _ev("UID:m\nSUMMARY:月末复盘\nDTSTART:20261030T200000\nDTEND:20261030T210000\nRRULE:FREQ=MONTHLY;BYDAY=-1FR"),
        _ev("UID:y\nSUMMARY:生日\nDTSTART;VALUE=DATE:20101225\nDTEND;VALUE=DATE:20101226\nRRULE:FREQ=YEARLY"),
    )
    assert titles(ics, date(2026, 12, 3)) == [("晨跑", "07:00")]
    assert titles(ics, date(2026, 12, 4)) == []                       # COUNT=3 用完
    assert ("双周组会", "19:00") in titles(ics, date(2026, 12, 15))
    assert ("双周组会", "19:00") not in titles(ics, date(2026, 12, 8))
    assert {t for t, _ in titles(ics, date(2026, 12, 25))} == {"生日", "月末复盘"}   # 12-25 是 12 月最后一个周五
    assert titles(ics, date(2026, 12, 18)) == []


def test_utc_start_unsupported_rule_and_cancelled_status():
    ics = _cal(
        # 每周二 01:00Z = 北京 09:00
        _ev("UID:u\nSUMMARY:线上讨论\nDTSTART:20261201T010000Z\nDTEND:20261201T020000Z\nRRULE:FREQ=WEEKLY"),
        # BYSETPOS 不支持：只保留第一次，不瞎猜
        _ev("UID:s\nSUMMARY:奇怪规则\nDTSTART:20261201T150000\nDTEND:20261201T160000\nRRULE:FREQ=MONTHLY;BYDAY=MO,TU;BYSETPOS=-1"),
        _ev("UID:c\nSUMMARY:已取消\nSTATUS:CANCELLED\nDTSTART:20261208T100000\nDTEND:20261208T110000"),
    )
    assert titles(ics, date(2026, 12, 8)) == [("线上讨论", "09:00")]
    assert titles(ics, date(2026, 12, 1)) == [("线上讨论", "09:00"), ("奇怪规则", "15:00")]
    assert titles(ics, date(2027, 1, 26)) == [("线上讨论", "09:00")]


def test_recurring_events_feed_free_blocks():
    ics = _cal(CLASS)
    events = parse_ics(ics, date(2026, 12, 16), tz=_tz())
    free = compute_free_blocks(events, date(2026, 12, 16), tz=_tz())
    assert free["free_slots"][0] == ("09:40", "22:00")
    assert free["busy_hours"] == 1.67
