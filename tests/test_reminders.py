"""D56：用户要求的提醒不占主动消息配额、不受安静时段限制、发没发出去都查得到。"""
import asyncio
import logging
import re
import tempfile
from datetime import datetime

from myagent.personal.approval import summarize
from myagent.personal.autonomy import AUTO
from myagent.personal.channels import FakeChannel
from myagent.extensions.mail.deadlines import is_promotional
from myagent.personal.scheduler import Job
from myagent.personal.telemetry import ZoneFormatter

from helpers import make_gateway


def _tool(gw, tool_name, **args):
    return gw.tools[tool_name].run(**args)


async def _drain(gw):
    """等后台任务全部结束：投递失败的重试是从任务里再 spawn 出来的。"""
    while gw.background:
        await asyncio.gather(*list(gw.background))


def _only_user_jobs(gw):
    """去掉内置任务：只看用户任务的触发，不让早报 / 心跳也跟着跑。"""
    for job_id in [k for k, j in gw.scheduler.jobs.items() if j.builtin]:
        del gw.scheduler.jobs[job_id]


def test_user_reminder_bypasses_quota_and_is_queryable_after_firing():
    """12-09 事故重现：早报 + 一条截止提醒之后，11:30 的一次性提醒被配额拦下，触发后任务又被删掉、查不到。"""
    async def scenario(gw, memory, clock, channels):
        _only_user_jobs(gw)
        clock.set(datetime(2026, 12, 9, 8, 0))
        assert await gw.delivery.fixed("morning", "早报正文", [])
        assert await gw.delivery.proactive("⏰ 24小时内截止提醒：交报告", "deadline", urgent_deadline=True)
        out = _tool(gw, "reminder_add", text="继续优化 PA 四件事", kind="once", at="2026-12-09T11:30")
        assert "已设提醒" in out
        assert "继续优化 PA 四件事" in await gw.command("/remind")          # 待发的也查得到
        clock.set(datetime(2026, 12, 9, 11, 30))
        fired = await gw.scheduler.tick()
        assert [j.handler for j in fired] == ["reminder"]
        await _drain(gw)
        assert channels["fake"].sent[-1] == "⏰ 提醒：继续优化 PA 四件事"
        assert memory.store.kv_get("proactive:2026-12-09") == 2          # 不占配额
        assert not gw.scheduler.jobs or all(j.builtin for j in gw.scheduler.jobs.values())
        listing = _tool(gw, "reminder_list")
        assert "已发" in listing and "继续优化 PA 四件事" in listing     # 一次性任务删了，记录还在
        assert "已发" in await gw.command("/remind")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, memory, clock, channels = make_gateway(tmp, [])
        asyncio.run(scenario(gw, memory, clock, channels))


def test_user_reminder_ignores_quiet_hours_but_heartbeat_does_not():
    async def scenario(gw, clock, channels):
        _only_user_jobs(gw)
        clock.set(datetime(2026, 12, 9, 23, 0))
        _tool(gw, "reminder_add", text="睡前吃药", kind="daily", at="23:30")
        clock.set(datetime(2026, 12, 9, 23, 30))
        await gw.scheduler.tick()
        await _drain(gw)
        assert channels["fake"].sent == ["⏰ 提醒：睡前吃药"]
        assert not await gw.delivery.proactive("心跳", "heartbeat")      # 系统消息照旧受安静时段约束
        rows = gw.memory.store.reminder_rows()
        assert {r["status"] for r in rows} == {"sent", "scheduled"}      # 周期提醒：登记了下一次
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, _, clock, channels = make_gateway(tmp, [])
        asyncio.run(scenario(gw, clock, channels))


def test_agent_job_falls_back_to_prompt_when_model_fails():
    """定时任务的模型调用失败（比如账户欠费 402）时，用户照样收到任务原文。"""
    def boom(_messages):
        raise RuntimeError("Error code: 402 - balance insufficient")

    async def scenario(gw, llm, clock, channels):
        _only_user_jobs(gw)
        clock.set(datetime(2026, 12, 9, 20, 0))
        _tool(gw, "cron_add", name="Hot100", prompt="读 hot100-plan.md，提醒今天的两题", kind="daily", at="21:00")
        llm.script[:] = [boom]
        clock.set(datetime(2026, 12, 9, 21, 0))
        await gw.scheduler.tick()
        await _drain(gw)
        msg = channels["fake"].sent[-1]
        assert "Hot100" in msg and "模型调用失败" in msg and "hot100-plan.md" in msg
        assert gw.memory.store.reminder_rows(status="sent")[0]["name"] == "Hot100"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, llm, _, clock, channels = make_gateway(tmp, [])
        asyncio.run(scenario(gw, llm, clock, channels))


def test_send_failure_retries_then_records_and_reports_missed():
    class Flaky(FakeChannel):
        down = True

        async def send(self, text):
            if self.down:
                raise RuntimeError("feishu down")
            await super().send(text)

    async def scenario(gw, memory, clock, channels):
        _only_user_jobs(gw)
        clock.set(datetime(2026, 12, 9, 11, 0))
        _tool(gw, "reminder_add", text="交实验报告", kind="once", at="2026-12-09T11:30")
        clock.set(datetime(2026, 12, 9, 11, 30))
        await gw.scheduler.tick()
        await _drain(gw)
        row = memory.store.reminder_rows()[0]
        assert row["status"] == "failed" and row["attempts"] == 4 and "feishu down" in row["error"]
        assert "失败" in _tool(gw, "reminder_list")
        assert any("错过的提醒" in m["content"] for m in gw.main_agent().session.messages()
                   if m.get("role") == "assistant" and isinstance(m.get("content"), str))
        channels["fake"].down = False
        clock.set(datetime(2026, 12, 10, 8, 0))
        assert await gw.delivery.fixed("morning", "早报正文", [])
        assert await gw.delivery.report_missed() == 1
        assert "这些提醒之前没发出去" in channels["fake"].sent[-1] and "交实验报告" in channels["fake"].sent[-1]
        assert await gw.delivery.report_missed() == 0                 # 只补报一次
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, memory, clock, channels = make_gateway(tmp, [], channels={"fake": Flaky("fake")})
        asyncio.run(scenario(gw, memory, clock, channels))


def test_promotional_deadlines_are_ignored_and_quota_block_logs_once(caplog):
    async def scenario(gw, memory, clock, channels):
        clock.set(datetime(2026, 12, 9, 8, 0))
        now = clock.time()
        memory.store.add_reminder("mail:1", "宝可梦通知：订阅套餐将于1天内到期，请及时续费", now + 3600, "mail:1")
        memory.store.add_reminder("mail:2", "导师要求周四前交开题报告", now + 7200, "mail:2")
        memory.store.add_reminder("mail:3", "课程平台：作业 3 明早截止", now + 7200, "mail:3")
        assert await gw.delivery.fixed("morning", "早报正文", [])
        assert await gw.jobs.urgent() == 1                   # 只发了开题报告
        assert "开题报告" in channels["fake"].sent[-1]
        assert memory.store.list_reminders(status="ignored")[0]["id"] == "mail:1"
        caplog.clear()
        for hour in (9, 10, 11):                                         # 配额用完后：只记一次 WARNING
            clock.set(datetime(2026, 12, 9, hour, 0))
            assert await gw.jobs.urgent() == 0
        assert sum("紧急提醒今天不再尝试" in r.message for r in caplog.records) == 1
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, memory, clock, channels = make_gateway(tmp, [])
        caplog.set_level("INFO")
        asyncio.run(scenario(gw, memory, clock, channels))


def test_reminder_tools_autonomy_and_cancel():
    async def scenario(gw, clock):
        policy = gw.autonomy.policy("main")
        assert gw.autonomy.level(gw.tools["reminder_add"], None, "main")[0] == AUTO
        assert policy(gw.tools["reminder_list"], {}, None)[0] == "allow"
        assert policy(gw.tools["reminder_add"], {}, None)[0] == "allow"
        assert policy(gw.tools["reminder_cancel"], {}, None)[0] == "ask"
        out = _tool(gw, "reminder_add", text="周会", kind="weekly", at="10:00", days="0")
        job_id = re.search(r"已设提醒 (\w+)", out).group(1)
        assert "取消" in await gw.command(f"/remind cancel {job_id}")
        assert job_id not in gw.scheduler.jobs
        assert gw.memory.store.reminder_rows()[0]["status"] == "cancelled"
        assert "内置任务不能删除" in await gw.command("/remind cancel heartbeat")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, _, clock, _ = make_gateway(tmp, [])
        asyncio.run(scenario(gw, clock))


def test_cancel_card_says_which_reminder():
    """12-25 录演示视频时发现：取消提醒的确认卡片只有内部编号，看不出取消的是哪一条。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, *_ = make_gateway(tmp, [])

        def card(tool="reminder_cancel", **args):         # 卡片只把第一行当标题，说明必须在这一行里说完
            return summarize(tool, args, gw.tools[tool].describe).split("\n")[0]

        def add(tool, **args):
            return re.search(r"(?:已设提醒|已创建定时任务) (\w+)", _tool(gw, tool, **args)).group(1)
        run = add("reminder_add", text="换鞋\n出门跑步", kind="weekly", at="19:30", days="4,0,2")
        assert card(job_id=run) == "取消提醒「换鞋 出门跑步」（每周一、三、五 19:30），之后不会再发"
        assert "（每天 21:00）" in card(job_id=add("reminder_add", text="复盘", kind="daily", at="21:00"))
        assert "（每 45 分钟）" in card(job_id=add("reminder_add", text="喝水", kind="every", minutes=45))
        assert "10-26 09:00" in card(job_id=add("reminder_add", text="取快递", kind="once", at="2026-10-26T09:00"))
        report = add("cron_add", name="周报", prompt="把这周的笔记整理成一段话", kind="weekly", at="20:00", days="6")
        for tool in ("reminder_cancel", "cron_remove"):
            assert card(tool, job_id=report) == "取消定时任务「周报」（每周日 20:00），之后不会再运行"
        assert "取消不了" in card(job_id="heartbeat")
        assert "没有编号为 nope 的提醒" in card(job_id="nope") and "没有编号" in card()


def test_existing_jobs_get_logged_on_startup():
    """升级前建的任务（cron.json 里已有）启动时补登记，/remind 能看到。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, _, _, _ = make_gateway(tmp, [])
        gw.scheduler.add(Job(name="daily-review", prompt="复盘", kind="daily", at="22:00"))
        gw2, _, _, _, _ = make_gateway(tmp, [])
        assert "daily-review" in gw2.reminders.describe()


def test_is_promotional():
    assert is_promotional("订阅套餐将于1天内到期，请及时续费")
    assert is_promotional("任何内容", "promotion")
    assert not is_promotional("导师要求周四前交开题报告", "study")


def test_log_timestamps_use_user_timezone():
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "m", None, None)
    rec.created = datetime.fromisoformat("2026-12-09T03:30:00+00:00").timestamp()
    rec.msecs = 0
    assert ZoneFormatter("%(asctime)s").format(rec).startswith("2026-12-09 11:30:00")
