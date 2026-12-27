"""D86：手机那边发不出去怎么办。起因是 12-27 断网 13 个小时：提醒重试 10 分钟就放弃，早报一直等到重启网关才补发，
开着的桌面端什么都没弹，前一天的对话也没整理成。"""
import asyncio
from datetime import datetime

from helpers import Router, make_gateway
from myagent.personal.channels import FakeChannel
from myagent.personal.delivery import SHOWN
from myagent.personal.jobs import RESEND_WAITS
from myagent.personal.scheduler import Job
from test_local_channel import boot, next_of, shutdown
from myagent.pa.client import connect


class Phone(FakeChannel):
    """手机那边：down 时发不出去也连不上；broken 时连得上、但发不出去（比如应用权限被收回）。"""

    def __init__(self):
        super().__init__("phone", remote=True)
        self.down = self.broken = False
        self.tries = 0

    async def reachable(self):
        return not self.down

    async def send(self, text):
        self.tries += 1
        if self.down or self.broken:
            raise OSError("UNEXPECTED_EOF_WHILE_READING")
        await super().send(text)

    async def send_card(self, card, text_fallback=""):
        await self.send(text_fallback)


class Desk(FakeChannel):
    """电脑上开着的窗口。closed 时和真的本机渠道一样，没有客户端就报错。"""

    def __init__(self):
        super().__init__("local")
        self.closed, self.popped, self.copies = False, [], []

    async def send(self, text, source="direct", *, missed=""):
        if self.closed:
            raise RuntimeError("没有在线的 CLI 客户端")
        self.popped.append((text, source, missed))

    async def mirror(self, text, source, *, via):
        self.copies.append((text, via))


def setup(tmp_path, start=datetime(2026, 12, 27, 11, 0), **kw):
    phone, desk = Phone(), Desk()
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], channels={"phone": phone, "local": desk}, start=start, **kw)
    for job_id in [k for k, j in gw.scheduler.jobs.items() if j.builtin and k != "resend"]:
        del gw.scheduler.jobs[job_id]
    return gw, memory, clock, phone, desk


async def settle(gw):
    while gw.background:
        await asyncio.gather(*list(gw.background))


async def tick(gw, clock, when):
    clock.set(when)
    fired = await gw.scheduler.tick()
    await settle(gw)
    return [j.id for j in fired]


def notes(gw):
    return [m["content"] for m in gw.main_agent().session.messages() if m.get("role") == "assistant"]


def at(hour, minute=0, day=27):
    return datetime(2026, 12, day, hour, minute)


# ---------- 提醒 ----------
def test_reminder_pops_up_on_the_computer_and_reaches_the_phone_once_it_is_back(tmp_path):
    """12-27 那次重演：11:30 的提醒 4 次都没发出去，12:06 网络恢复。"""
    async def main():
        gw, memory, clock, phone, desk = setup(tmp_path, morning_brief="off")
        gw.tools["reminder_add"].run(text="想想动态页", kind="once", at="2026-12-27T11:30")
        phone.down = True
        await tick(gw, clock, at(11, 30))
        assert desk.popped == [("⏰ 提醒：想想动态页", "想想动态页", "phone")]          # 当场弹一次，重试不再弹
        row = memory.store.reminder_rows()[0]
        assert row["status"] == "failed" and row["attempts"] == 4 and row["error"].startswith(SHOWN)
        assert SHOWN in gw.reminders.describe()
        assert len(notes(gw)) == 1 and "想想动态页" in notes(gw)[0]                    # 对话里也只记一次

        tried = phone.tries
        assert "resend" in await tick(gw, clock, at(11, 50)) and phone.tries == tried   # 还连不上：不硬发
        phone.down = False
        await tick(gw, clock, at(12, 6))
        assert len(phone.sent) == 1 and "之前没发出去" in phone.sent[0] and "11:30" in phone.sent[0]
        assert not desk.copies and len(desk.popped) == 1                                 # 电脑上看过了，不再同步一份
        await tick(gw, clock, at(12, 20))
        assert len(phone.sent) == 1                                                      # 只补一次
    asyncio.run(main())


def test_without_a_window_open_the_make_up_message_is_copied_later(tmp_path):
    async def main():
        gw, memory, clock, phone, desk = setup(tmp_path, morning_brief="off")
        gw.tools["reminder_add"].run(text="交报告", kind="once", at="2026-12-27T11:30")
        phone.down = desk.closed = True
        await tick(gw, clock, at(11, 30))
        assert not desk.popped and SHOWN not in memory.store.reminder_rows()[0]["error"]
        assert "错过的提醒" in notes(gw)[0]
        phone.down = desk.closed = False
        await tick(gw, clock, at(12, 6))
        assert "交报告" in phone.sent[0] and desk.copies[0][1] == "phone"
    asyncio.run(main())


def test_reminder_that_recovers_within_ten_minutes_is_not_repeated_on_the_computer(tmp_path):
    async def main():
        gw, memory, clock, phone, desk = setup(tmp_path)
        phone.down = True
        real = phone.send

        async def send(text):                    # 第三次重试时网络好了
            phone.down = phone.tries < 2
            await real(text)
        phone.send = send
        await gw.delivery.user_job(Job(name="喝水", prompt="喝水", kind="once", handler="reminder"), "⏰ 提醒：喝水")
        await settle(gw)
        assert phone.sent == ["⏰ 提醒：喝水"] and len(desk.popped) == 1 and not desk.copies
        assert memory.store.reminder_rows()[0]["status"] == "sent" and len(notes(gw)) == 1
    asyncio.run(main())


def test_reminder_cut_off_by_a_restart_is_made_up(tmp_path):
    """重试到一半就关机：记录停在“发送中”，以前再也不会有人管它。"""
    async def main():
        gw, memory, clock, phone, _ = setup(tmp_path, morning_brief="off")
        gw.reminders.begin(Job(name="拿快递", prompt="拿快递", kind="once", handler="reminder"), clock.time())
        gw.reminders.sync()
        assert memory.store.reminder_rows()[0]["status"] == "failed"
        await tick(gw, clock, at(11, 10))
        assert "拿快递" in phone.sent[0]
    asyncio.run(main())


def test_nothing_is_made_up_at_night(tmp_path):
    async def main():
        gw, memory, clock, phone, desk = setup(tmp_path, morning_brief="off", evening_checkin="off", start=at(22, 30))
        gw.tools["reminder_add"].run(text="睡前吃药", kind="once", at="2026-12-27T22:50")
        phone.down = True
        await tick(gw, clock, at(22, 50))
        phone.down = False
        for when in (at(23, 30), at(3, 0, 28)):
            await tick(gw, clock, when)
            assert not phone.sent
        await tick(gw, clock, at(8, 20, 28))
        assert "睡前吃药" in phone.sent[0]
    asyncio.run(main())


# ---------- 早晚报 ----------
def test_brief_is_rewritten_and_sent_when_the_phone_is_back(tmp_path):
    async def main():
        gw, memory, clock, phone, desk = setup(tmp_path, start=at(7, 31))
        written, compose = [], gw.jobs.day

        async def day():                         # 每写一份早报都会先问今天的日程
            written.append(clock.now().strftime("%H:%M"))
            return await compose()
        gw.jobs.day = day
        phone.down = True
        assert await gw.jobs.morning() is None
        assert [(s, m) for _, s, m in desk.popped] == [("morning", "phone")]
        for when in (at(8, 5), at(9, 0), at(11, 0)):
            await tick(gw, clock, when)
        assert written == ["07:31"] and phone.tries == 1        # 连不上的时候不重写，不白花模型的钱
        phone.down = False
        await tick(gw, clock, at(12, 6))
        assert written == ["07:31", "12:06"] and len(phone.sent) == 1 and "早报" in phone.sent[0]
        assert memory.store.get_brief("2026-12-27", "morning") is not None
        assert "resend" in await tick(gw, clock, at(12, 20)) and len(phone.sent) == 1
        assert not gw.jobs.owed_briefs()
    asyncio.run(main())


def test_brief_stops_trying_when_the_channel_answers_but_refuses(tmp_path):
    """连得上、但一直发不出去：隔得越来越久，几次之后就算了；电脑上也只弹一次。"""
    async def main():
        gw, memory, clock, phone, desk = setup(tmp_path, start=at(7, 31))
        phone.broken = True
        await gw.jobs.morning()
        for minute in range(0, 13 * 60, 5):
            await tick(gw, clock, at(8 + minute // 60, minute % 60))
        assert phone.tries == 1 + len(RESEND_WAITS) and len(desk.popped) == 1
    asyncio.run(main())


def test_only_one_copy_is_written_at_a_time_and_turned_off_means_off(tmp_path):
    async def main():
        gw, memory, clock, phone, _ = setup(tmp_path, start=at(7, 31))
        written, compose = [], gw.jobs.day

        async def day():
            written.append(1)
            await asyncio.sleep(0.02)
            return await compose()
        gw.jobs.day = day
        got = await asyncio.gather(gw.jobs.morning(), gw.jobs.catch_up(), gw.jobs.resend())
        assert len(written) == len(phone.sent) == 1 and sum(bool(g) for g in got) == 1
    asyncio.run(main())
    (tmp_path / "off").mkdir()
    gw, _, _, phone, _ = setup(tmp_path / "off", start=at(22, 0), morning_brief="off", evening_checkin="off")
    assert asyncio.run(gw.jobs.catch_up()) == [] and not phone.sent      # 以前关掉早报的人每次开机还会收到


# ---------- 系统自己发起的 ----------
def test_own_messages_count_when_shown_but_urgent_ones_still_wait_for_the_phone(tmp_path):
    async def main():
        gw, memory, clock, phone, desk = setup(tmp_path)
        count = lambda: memory.store.kv_get("proactive:2026-12-27", 0)
        phone.down = True
        assert await gw.delivery.proactive("该复习了", "heartbeat") and count() == 1
        for _ in range(2):                       # 每小时查一次
            assert not await gw.delivery.proactive("报告今晚截止", "deadline", urgent_deadline=True)
        assert [t for t, *_ in desk.popped] == ["该复习了", "报告今晚截止"] and count() == 1
        phone.down = False
        assert await gw.delivery.proactive("报告今晚截止", "deadline", urgent_deadline=True) and count() == 2
        phone.down = True
        assert await gw.delivery.user("判断好了", "judgment") == (True, "")           # 跑完的结果没有重试：看得到就算给到了
        desk.closed = True
        assert not (await gw.delivery.user("判断好了", "judgment"))[0]
    asyncio.run(main())


def test_the_check_leaves_no_trace_when_nothing_is_owed(tmp_path):
    async def main():
        gw, _, clock, phone, _ = setup(tmp_path, morning_brief="off")
        assert await tick(gw, clock, at(11, 10)) == ["resend"]
        path = gw.cfg.home / "logs" / "traces.jsonl"
        assert not path.is_file() or "resend" not in path.read_text(encoding="utf-8")
    asyncio.run(main())


def test_the_window_says_which_channel_failed(tmp_path):
    """走真的本机渠道：桌面端和 TUI 收到的消息带着是谁没发出去。"""
    async def main():
        gw, _, home, task = await boot(tmp_path, feishu=True)

        async def fail(text):
            raise OSError("断网")
        gw.channels["feishu"].send = fail
        assert not await gw.channels["local"].reachable()
        tui = await connect(home, client="tui")
        assert await gw.channels["local"].reachable()
        await gw.delivery.user("跑完了", "judgment")
        msg = await next_of(tui, "proactive")
        assert msg["missed"] == "feishu" and msg["mirror"] is False and msg["source"] == "judgment"
        await tui.close()
        await shutdown(gw, task)
    asyncio.run(main())


# ---------- 旧会话的整理 ----------
class APIConnectionError(Exception):
    pass


def _chat(gw, *said):
    session = gw.main_agent().session
    for text in said:
        session.add_message({"role": "user", "content": text}, raw=text)
        session.add_message({"role": "assistant", "content": "好"})
    return session.path.name


def _raise(e):
    def reply(_messages):
        raise e
    return reply


def _episodes(memory):
    return [r["text"] for r in memory.store.db.execute("SELECT text FROM memories WHERE kind = 'episode' ORDER BY id")]


DONE = {"episodes": [{"text": "聊了断网的事", "importance": 5, "space": "study"}]}


def test_session_not_archived_offline_is_redone_every_hour_until_it_works(tmp_path):
    async def main():
        off = _raise(APIConnectionError("Connection error."))
        gw, memory, _, _, _ = setup(tmp_path, router=Router(episode=[off] * 5 + [DONE]))
        name = _chat(gw, "网络断了")
        gw.rotate("nightly")
        gw.redo_archives()                        # 还在做：不会同时做两份
        await memory.drain()
        assert memory.owed_archives() == {name: 0} and not _episodes(memory)
        for _ in range(4):                        # 断网不算次数，断多久都不放弃
            gw.redo_archives()
            await memory.drain()
        assert memory.owed_archives() == {name: 0}
        gw.redo_archives()
        await memory.drain()
        assert _episodes(memory) == ["聊了断网的事"] and memory.owed_archives() == {}
        gw.redo_archives()
        await memory.drain()
        assert len(_episodes(memory)) == 1
    asyncio.run(main())


def test_session_the_model_cannot_archive_is_given_up(tmp_path):
    async def main():
        router = Router(episode=["这不是 JSON"] * 9)
        gw, memory, *_ = setup(tmp_path, router=router)
        _chat(gw, "随便聊聊")
        gw.rotate()
        await memory.drain()
        for _ in range(5):
            gw.redo_archives()
            await memory.drain()
        assert len(router.calls["episode"]) == 3 and memory.owed_archives() == {}
    asyncio.run(main())


def test_half_done_archive_writes_nothing_so_redoing_does_not_duplicate(tmp_path):
    async def main():
        off = _raise(APIConnectionError("Connection error."))
        gw, memory, *_ = setup(tmp_path, router=Router(episode=[DONE, off, DONE, DONE]))
        _chat(gw, "甲" * 5000, "乙" * 5000)          # 两段：第一段做完了才断网
        gw.rotate()
        await memory.drain()
        assert not _episodes(memory)
        gw.redo_archives()
        await memory.drain()
        assert len(_episodes(memory)) == 2
    asyncio.run(main())


def test_failures_from_before_the_upgrade_are_picked_up(tmp_path):
    """以前没有这本账：从变更记录里找最近 7 天失败过、一条经历都没留下的。"""
    async def main():
        gw, memory, clock, _, _ = setup(tmp_path, router=Router(episode=[DONE]))
        name = _chat(gw, "前天聊的")
        with memory.store.db:
            clock.set(at(12, 0, 10))
            memory.store.log("ERROR", None, None, "archive:main-old.jsonl: APIConnectionError('x')", "system")      # 太久了
            clock.set(at(3, 30))
            memory.store.log("ERROR", None, None, f"archive:{name}: APIConnectionError('Connection error.')", "system")
            memory.store.log("ERROR", None, None, "archive:main-done.jsonl: JSONDecodeError('x')", "system")
        memory.store.add("episode", "后来整理成了", source={"session": "main-done.jsonl"})
        assert memory.owed_archives() == {name: 0}
        gw.redo_archives()
        await memory.drain()
        assert "聊了断网的事" in _episodes(memory) and memory.owed_archives() == {}
    asyncio.run(main())
