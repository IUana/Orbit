"""D82：任务运行中又发了一条消息，用户选“打断当前任务”或“排到下一轮”。网关侧的顺序、TUI 侧的选择面板和按键。"""
import asyncio

import pytest
from prompt_toolkit.buffer import Buffer

from helpers import call, make_gateway
from myagent.pa.client import connect
from myagent.personal.channels import FakeChannel, Inbound
from myagent.tools import Tool, params
from test_local_channel import boot, next_of, shutdown
from test_pa_tui import _feed, _text, _tui
from test_ux_fixes import _drive_tui


class InputChannel(FakeChannel):
    """有输入框的渠道（TUI）：记录退回的消息、排队的变化和哪一条开始处理了。"""

    def __init__(self, name="fake"):
        super().__init__(name)
        self.returned, self.queue, self.started = [], [], []

    async def return_input(self, texts):
        self.returned.append(texts)

    def queue_changed(self, texts):
        self.queue.append(texts)

    def turn_started(self, ref):
        self.started.append(ref)


def gateway(tmp_path, script):
    """主会话里有个等放行的工具 wait：放行之前任务一直在跑。"""
    ch = InputChannel()
    gw, llm, *_ = make_gateway(tmp_path, script, channels={"fake": ch, "other": InputChannel("other")})
    gate = asyncio.Event()

    async def wait():
        await gate.wait()
        return "done"
    gw.tools["wait"] = Tool("wait", "", params([]), wait, read_only=True)
    return gw, llm, ch, gate


async def start(gw, text="开始一个长任务", channel="fake"):
    await gw.handle(Inbound(channel, text))
    await asyncio.sleep(0.05)
    assert gw.busy()


async def drain(gw):
    """像 run_forever 那样处理到没有事为止。"""
    for _ in range(20):
        if gw.busy():
            await asyncio.gather(gw.main_task, return_exceptions=True)
        await asyncio.sleep(0)
        if gw.inbox.empty() and not gw.busy():
            return
        while not gw.inbox.empty():
            await gw.handle(gw.inbox.get_nowait())
    raise AssertionError("一直没处理完")


WAIT = {"content": None, "tool_calls": [call("1", "wait")]}


# ---------- 网关 ----------
def test_queued_messages_wait_and_run_one_by_one_in_order(tmp_path):
    gw, llm, ch, gate = gateway(tmp_path, [WAIT, "长任务做完了", "第二条的回答", "第三条的回答"])

    async def main():
        await start(gw)
        await gw.handle(Inbound("fake", "第二条", if_busy="queue", ref="m2"))
        await gw.handle(Inbound("fake", "第三条", if_busy="queue", ref="m3"))
        assert gw.main.inbox == [] and ch.queue[-1] == ["第二条", "第三条"] and ch.started == []   # 没有插进这一轮
        gate.set()
        await drain(gw)
    asyncio.run(main())
    assert ch.replies == ["长任务做完了", "第二条的回答", "第三条的回答"] and ch.started == ["m2", "m3"] and ch.queue[-1] == []
    assert [t["text"] for t in gw.main.session.user_turns()] == ["开始一个长任务", "第二条", "第三条"]
    assert "<interrupted>" not in str(gw.main.session.messages())


def test_interrupt_stops_now_and_goes_before_the_queue(tmp_path):
    gw, llm, ch, gate = gateway(tmp_path, [WAIT, "插队的回答", "排队的回答"])

    async def main():
        await start(gw)
        await gw.handle(Inbound("fake", "排队的", if_busy="queue", ref="m2"))
        await gw.handle(Inbound("fake", "先看这个", if_busy="interrupt", ref="m3"))
        await drain(gw)                                               # 没放行 wait：不打断的话会一直卡着
    asyncio.run(main())
    assert ch.replies == ["[已停止]", "插队的回答", "排队的回答"] and ch.started == ["m3", "m2"] and ch.returned == []
    msgs = gw.main.session.messages()
    assert next(m for m in msgs if m["role"] == "tool")["content"].startswith("[ERROR] 用户中断")      # 不变量 1
    users = [m["content"] for m in msgs if m["role"] == "user"]
    assert "用户打断了上一个任务" in users[1] and users[1].endswith("先看这个") and "<interrupted>" not in users[2]
    assert [t["text"] for t in gw.main.session.user_turns()][1] == "先看这个"                      # 说明不算用户原话


def test_stop_returns_queued_messages_instead_of_running_them(tmp_path):
    gw, llm, ch, gate = gateway(tmp_path, [WAIT, "不该出现"])

    async def main():
        await start(gw)
        await gw.handle(Inbound("fake", "/判断 要不要换方向", if_busy="queue"))
        await gw.handle(Inbound("other", "别的窗口排的", if_busy="queue"))
        gw.stop_run()
        await asyncio.gather(gw.main_task, return_exceptions=True)
    asyncio.run(main())
    assert ch.returned == [["/判断 要不要换方向"]] and ch.queue[-1] == []       # 退回的是用户敲的原话
    assert [i.text for i in list(gw.inbox._queue)] == ["别的窗口排的"]         # 别的渠道排的不受影响


def test_only_own_task_can_be_interrupted_and_default_is_still_steering(tmp_path):
    gw, llm, ch, gate = gateway(tmp_path, [WAIT, "好"])

    async def main():
        await start(gw)
        await gw.handle(Inbound("other", "停下来听我说", if_busy="interrupt"))
        assert gw.busy() and [i.text for i in gw.followups] == ["停下来听我说"]
        await gw.handle(Inbound("fake", "飞书那样的插话"))             # 没说怎么办：照旧插进这一轮
        assert gw.main.inbox == ["飞书那样的插话"]
        gw.followups.clear()
        gate.set()
        await asyncio.gather(gw.main_task, return_exceptions=True)
    asyncio.run(main())


def test_over_the_wire_command_reply_does_not_end_the_running_task(tmp_path):
    """真连一次：运行中发斜杠命令，它的回复带 running，任务自己的回复不带；排队的那条轮到时有通知。"""
    async def main():
        gw, llm, home, task = await boot(tmp_path, [WAIT, "做完了", "第二条的回答"])
        gate = asyncio.Event()

        async def wait():
            await gate.wait()
            return "done"
        gw.tools["wait"] = Tool("wait", "", params([]), wait, read_only=True)
        gw.main = None
        c = await connect(home, client="tui")
        assert "if_busy" in c.welcome["features"]
        await c.send({"type": "input", "text": "跑", "if_busy": "queue", "id": "m1"})
        await next_of(c, "tool_start")
        await c.send({"type": "input", "text": "/task"})
        assert (await next_of(c, "reply"))["running"] is True
        await c.send({"type": "input", "text": "第二条", "if_busy": "queue", "id": "m2"})
        assert (await next_of(c, "queued"))["texts"] == ["第二条"]
        gate.set()
        end = await next_of(c, "reply")
        assert end["text"] == "做完了" and "running" not in end
        assert (await next_of(c, "turn_started"))["id"] == "m2"
        assert (await next_of(c, "reply"))["text"] == "第二条的回答"
        await c.close()
        await shutdown(gw, task)
    asyncio.run(main())


# ---------- TUI ----------
TOOL = {"type": "tool_start", "name": "shell", "args": {}}


def running_tui(tmp_path):
    tui = _tui(tmp_path)
    asyncio.run(tui.submit("跑个长任务"))
    _feed(tui, [TOOL])
    return tui


def test_message_during_a_task_asks_first_and_is_not_sent(tmp_path):
    tui = running_tui(tmp_path)
    n = len(tui.client.sent)
    asyncio.run(tui.submit("顺便查一下天气"))
    live = _text(tui.view.live())
    assert len(tui.client.sent) == n and "顺便查一下天气" in live
    assert "[1] 打断当前任务" in live and "› [2] 排到下一轮" in live and "Esc 放回输入框" in tui.view.footer_hint()
    asyncio.run(tui.submit("还有明天的"))                                  # 还没选又写一条：并到一起
    asyncio.run(tui.choose_busy())
    sent = tui.client.sent[-1]
    assert sent["text"] == "顺便查一下天气\n还有明天的" and sent["if_busy"] == "queue" and tui.view.choice is None
    assert "顺便查一下天气" not in _text(tui.emitted)                      # 还没轮到，不当成已经说了的话
    _feed(tui, [{"type": "queued", "texts": [sent["text"]]}])
    assert "排到下一轮：顺便查一下天气 还有明天的" in _text(tui.view.live())
    _feed(tui, [{"type": "tool_end", "name": "shell", "result": "ok"}, {"type": "reply", "text": "长任务的结果"},
                {"type": "queued", "texts": []}, {"type": "turn_started", "id": sent["id"]}])
    out = _text(tui.emitted)
    assert out.index("长任务的结果") < out.index("顺便查一下天气") and tui.view.turn


def test_slash_commands_go_straight_through_and_do_not_close_the_task(tmp_path):
    tui = running_tui(tmp_path)
    _feed(tui, [{"type": "approval_request", "id": "a1", "tool": "shell", "summary": "装依赖"}])
    asyncio.run(tui.submit("/task"))
    assert tui.client.sent[-1]["text"] == "/task" and tui.view.choice is None
    _feed(tui, [{"type": "reply", "text": "没有任务", "running": True}])
    assert tui.view.turn and tui.view.approval and tui.view.pending         # 以前这里会把待答的审批和工具一起收掉
    assert "没有结果" not in _text(tui.emitted)
    idle = _tui(tmp_path)
    asyncio.run(idle.submit("/brief"))                                     # 只有命令在跑：没有任务可打断，照常发
    asyncio.run(idle.submit("你好"))
    assert idle.view.choice is None and idle.client.sent[-1]["text"] == "你好"


@pytest.mark.parametrize("end, sent, notice", [
    ({"type": "reply", "text": "做完了"}, True, "直接发出去了"),
    ({"type": "reply", "text": "[已停止]"}, False, "放回输入框"),
    ({"type": "_closed"}, False, "网关断开了"),
])
def test_task_ends_before_choosing(tmp_path, end, sent, notice):
    async def main():
        tui = _tui(tmp_path)
        tui.buffer = Buffer()
        await tui.submit("跑")
        await tui.emit(tui.view.handle(TOOL))
        await tui.submit("还没选的")
        tui.buffer.text = "草稿"
        await tui.emit(tui.view.handle(end))
        await tui.settle_choice(end)
        assert (tui.client.sent[-1]["text"] == "还没选的") is sent and tui.view.choice is None and notice in tui.notice
        lost = "跑\n" if end["type"] == "_closed" else ""                       # 断开时网关还没说收到的那句也退回来（D97）
        assert tui.buffer.text == ("草稿" if sent else f"{lost}还没选的\n草稿")
    asyncio.run(main())


@pytest.mark.parametrize("keys, mode, text", [
    (["新消息", "\r", "\r"], "queue", ""),              # 默认是排队：连按两次 Enter 不会停掉任务
    (["新消息", "\r", "1"], "interrupt", ""),
    (["新消息", "\r", "2"], "queue", ""),
    (["新消息", "\r", "\x1b[A", "\r"], "interrupt", ""),
    (["新消息", "\r", "\x1b"], None, "新消息"),           # Esc 只收回这一条，不中断任务
    (["新消息", "\r", "补充", "1"], None, "补充1"),       # 又在打字：数字归输入框
])
def test_choice_keys(tmp_path, keys, mode, text):
    tui, left = _drive_tui(tmp_path, keys, [TOOL])
    assert left == text
    assert [m.get("if_busy") for m in tui.client.sent] == ([mode] if mode else [])


def test_old_gateway_falls_back_to_plain_input(tmp_path):
    tui = running_tui(tmp_path)
    tui.can_choose = False
    asyncio.run(tui.submit("补一句"))
    assert tui.client.sent[-1] == {"type": "input", "text": "补一句"} and tui.view.choice is None
