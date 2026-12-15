"""12-10 实机反馈：邮件提醒只提当天（过去 24 小时）收到的，之前的邮件不重复提。全部离线。

旧问题：IMAP 只读打开不会把邮件标成已读，“最近 10 封未读”里几个月前没点开的邮件天天被拉进早报；
没写截止日的邮件被编成“现在 + 24 小时”截止，天天进紧急提醒；过期的截止日也一直留在今日计划里。
"""
import asyncio
import email.header
import tempfile
from datetime import datetime
from pathlib import Path

from helpers import make_memory
from myagent.llm import FakeLLM
from myagent.personal.config import Config
from myagent.personal.daily.brief import build_morning_brief, ingest_daily_sources
from myagent.personal.daily.checkin import compose_evening_checkin
from myagent.personal.daily.planner import select_daily_plan
from myagent.personal.daily.sources.mail import fetch_unread_mails_sync, imap_since

CAL = {"events": [], "free_hours": 4.0, "max_block_hours": 2.0}


def _mail(ext_id, title, published):
    return {"source": "mail", "ext_id": ext_id, "url": "", "title": title, "published": published,
            "body": f"{title}，请尽快回复。"}


def _q(due=None):
    return FakeLLM(completions=lambda m: {"category": "action", "action_needed": True, "due_date": due,
                                          "summary": "需要回复的邮件"})


def test_brief_shows_only_recent_mail_once_and_never_invents_deadlines():
    async def scenario(tmp):
        memory, clock = make_memory(tmp, start=datetime(2026, 12, 10, 7, 30))
        store, cfg = memory.store, Config(home=Path(tmp) / "home")
        now = clock.time()
        raw = [_mail("<today>", "今天收到的通知", now - 3600), _mail("<sept>", "九月没点开的邮件", now - 80 * 86400)]
        b1 = await build_morning_brief(cfg, store, FakeLLM(), _q(), clock, raw_items=raw, cal_info=CAL)
        assert "今天收到的通知" in b1["text"] and "九月没点开的邮件" not in b1["text"]
        assert store.list_reminders(status="open") == []          # 没写截止日：不编“明天截止”
        clock.advance(days=1)                                      # 第二天邮件还是未读，又被拉到
        b2 = await build_morning_brief(cfg, store, FakeLLM(), _q(), clock, raw_items=raw, cal_info=CAL)
        assert "[邮件待办]" not in b2["text"]                       # 已经提过，不再重复

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_only_explicit_future_due_dates_become_deadlines_and_stale_ones_are_cleaned():
    async def scenario(tmp):
        memory, clock = make_memory(tmp, start=datetime(2026, 12, 10, 7, 30))
        store, now = memory.store, clock.time()
        await ingest_daily_sources(store, _q("2026-12-11"), clock, raw_items=[_mail("<a>", "明天交报告", now)])
        await ingest_daily_sources(store, _q("2026-12-01"), clock, raw_items=[_mail("<b>", "上周就截止了", now)])
        assert [r["text"] for r in store.list_reminders(status="open")] == ["需要回复的邮件"]
        # 旧版本编出来的截止日：分读结果里没有 due_date，早报时清掉
        await ingest_daily_sources(store, _q(None), clock, raw_items=[_mail("<c>", "旧邮件", now - 30 * 86400)])
        item = store.db.execute("SELECT id FROM items WHERE ext_id = '<c>'").fetchone()["id"]
        store.add_reminder(f"mail:{item}", "旧邮件", now + 3600, f"mail:{item}")
        cfg = Config(home=Path(tmp) / "home")
        await build_morning_brief(cfg, store, FakeLLM(), _q(), clock, raw_items=[], cal_info=CAL)
        assert store.list_reminders(status="ignored")[0]["id"] == f"mail:{item}"
        # 过期的截止日不再出现在今日计划和晚间打卡里
        store.add_reminder("r-old", "已经过期的事", now - 3600, "manual")
        titles = [p["title"] for p in select_daily_plan(store, clock, free_info=CAL)]
        assert "已经过期的事" not in titles and "需要回复的邮件" in titles
        evening = await compose_evening_checkin(store, FakeLLM(), clock)
        assert "已经过期的事" not in (evening["text"] if isinstance(evening, dict) else evening)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_imap_searches_since_window_and_drops_older_dates():
    def rfc(mid, subject, date_hdr):
        s = email.header.Header(subject, "utf-8").encode().encode("ascii")
        return (b"From: a@example.edu.cn\r\nSubject: " + s + b"\r\nMessage-ID: <" + mid + b">\r\nDate: "
                + date_hdr + b"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nhello")
    msgs = {b"1": rfc(b"old", "前天的邮件", b"Tue, 08 Dec 2026 09:00:00 +0800"),
            b"2": rfc(b"new", "今天的邮件", b"Thu, 10 Dec 2026 06:00:00 +0800")}
    searched = []

    class FakeIMAP:
        def __init__(self, host, port):
            pass

        def login(self, user, password):
            return ("OK", [])

        def select(self, mailbox="INBOX", readonly=False):
            assert readonly
            return ("OK", [b"2"])

        def search(self, charset, criterion):
            searched.append(criterion)
            return ("OK", [b"1 2"])      # 服务器按日期粗筛，前天的也可能回来

        def fetch(self, num, parts):
            return ("OK", [(b"x", msgs[num])])

        def logout(self):
            return ("BYE", [])

    since = datetime.fromisoformat("2026-12-09T07:30:00+08:00").timestamp()
    got = fetch_unread_mails_sync("h", "u", "p", imap_cls=FakeIMAP, since=since)
    assert [m["title"] for m in got] == ["今天的邮件"]
    assert searched == ["(UNSEEN SINCE 07-Dec-2026)"]                # 英文月份，不随系统 locale 变
    assert imap_since(datetime.fromisoformat("2026-01-02T03:00:00+08:00").timestamp()) == "31-Dec-2025"
