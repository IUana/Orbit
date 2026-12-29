"""D97 第 1 步：程序被强行结束也不丢。日志修得回来、没处理的话还在、审批过后还能点、网关崩了自己起来。"""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.buffer import Buffer

from helpers import call, make_gateway, say
from myagent.agent import Agent
from myagent.extensions.feishu.channel import FeishuChannel
from myagent.pa import supervise
from myagent.personal.approval import late_card
from myagent.personal.channels import FakeChannel, Inbound
from myagent.personal.recovery import FRESH, RUNNING
from myagent.session import INTERRUPTED, NOT_STARTED, Session
from myagent.tools import Tool, params
from test_local_channel import EARLY, boot, connect, next_of, shutdown
from test_pa_tui import _text, _tui

ROOT = Path(__file__).resolve().parents[1]
LATER = datetime(2026, 10, 25, 11, 0)       # 测试网关都从 10:00 起，这是一小时后
QUIET = {"morning_brief": "off", "evening_checkin": "off"}


# ---------------- 会话日志 ----------------
def user(text):
    return {"role": "user", "content": text}


def test_half_written_last_line_is_set_aside_only_when_writing_again(tmp_path):
    path = tmp_path / "s.jsonl"
    s = Session(path)
    s.add_message(user("第一句"), raw="第一句")
    s.add_message(user("第二句"), raw="第二句")
    path.write_bytes(path.read_bytes()[:-20])                      # 断电：最后一行只写了一半，还断在一个汉字中间
    broken = path.read_bytes()
    s = Session(path)
    assert [m["content"] for m in s.messages()] == ["第一句"] and path.read_bytes() == broken      # 只是打开来看，不改文件
    s.add_message(user("第三句"), raw="第三句")
    assert [m["content"] for m in Session(path).messages()] == ["第一句", "第三句"]
    assert (tmp_path / "s.jsonl.broken").read_bytes().strip() == broken.split(b"\n")[-1].strip()          # 写坏的半行还留着


def test_two_readers_of_a_damaged_log_do_not_cut_each_other(tmp_path):
    path = tmp_path / "s.jsonl"
    Session(path).add_message(user("一"))
    path.write_bytes(path.read_bytes() + b'{"type": "mess')
    a, b = Session(path), Session(path)
    a.add_message(user("二"))
    b.add_message(user("三"))                                       # b 记着的“末尾半行”已经过时了
    assert [m["content"] for m in Session(path).messages()] == ["一", "二", "三"]


@pytest.mark.parametrize("tail, kept", [(b"", 2), (b"\x00" * 64, 1), (b"\xe5\xa5", 1)])
def test_other_kinds_of_damaged_tail(tmp_path, tail, kept):
    path = tmp_path / "s.jsonl"
    s = Session(path)
    s.add_message(user("一"))
    if kept == 2:                                                  # 内容完整，只差一个换行：算数
        s.add_message(user("二"))
        path.write_bytes(path.read_bytes().rstrip())
    else:
        path.write_bytes(path.read_bytes() + tail)
    s = Session(path)
    assert len(s.events) == kept
    s.add_message(user("末"))
    assert len(Session(path).events) == kept + 1


def test_damaged_middle_line_keeps_event_numbers(tmp_path):
    path = tmp_path / "s.jsonl"
    s = Session(path)
    for t in "甲乙丙":
        s.add_message(user(t), raw=t)
    lines = path.read_bytes().split(b"\n")
    path.write_bytes(b"\n".join([lines[0], lines[1][:15], *lines[2:]]))
    s = Session(path)
    assert [(t["text"], t["at"]) for t in s.user_turns()] == [("甲", 0), ("丙", 2)]               # 记忆、作答按编号指过来，不能错位


def test_line_separator_inside_a_message_does_not_split_the_log(tmp_path):
    text = "从网页贴来的\u2028第二行\x85第三行"
    Session(tmp_path / "s.jsonl").add_message(user(text), raw=text)
    assert Session(tmp_path / "s.jsonl").user_turns()[0]["text"] == text


def test_failed_write_leaves_no_half_line(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    s = Session(path)
    s.add_message(user("一"))
    monkeypatch.setattr(Session, "fsync", True)
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("磁盘满了")))
    with pytest.raises(OSError):
        s.add_message(user("二"))
    monkeypatch.undo()
    s.add_message(user("三"))
    assert [m["content"] for m in Session(path).messages()] == ["一", "三"] == [m["content"] for m in s.messages()]


def test_calls_without_results_are_answered_before_the_next_message(tmp_path):
    s = Session(tmp_path / "s.jsonl")
    s.add_message(user("查一下"))
    s.add_message({"role": "assistant", "content": None, "tool_calls": [call("c1", "a"), call("c2", "b"), call("c3", "c")]})
    s.add_message({"role": "tool", "tool_call_id": "c1", "content": "好了"})
    s = Session(tmp_path / "s.jsonl")                               # 做第二个的时候被杀了
    s.add_message(user("继续"))
    assert [(m["tool_call_id"], m["content"]) for m in s.messages() if m["role"] == "tool"] == [("c1", "好了"), ("c2", INTERRUPTED), ("c3", NOT_STARTED)]
    assert s.messages()[-1]["content"] == "继续" and s.open_calls == []


# ---------------- 收件箱 ----------------
class Dead(BaseException):
    """假装进程在这里没了：后面的收尾一行都不跑。"""


def restart(tmp_path, script=(), **kw):
    """同一个目录再起一个网关，走启动时的对账。"""
    gw, llm, memory, clock, chans = make_gateway(tmp_path, list(script), **{**QUIET, **kw})
    gw.recovery.wait = 0.0
    gw.recovery.prepare()
    return gw, llm, clock, next(iter(chans.values()))


async def settle(gw):
    """像 run_forever 那样，把重启后要办的、收件箱里的都办完。"""
    await asyncio.wait_for(gw.recovery.run(), 5) if gw.recovery.todo else None
    for _ in range(20):
        while not gw.inbox.empty():
            await gw.handle(gw.inbox.get_nowait())
        if gw.busy():
            await gw.main_task
            await asyncio.sleep(0)
        elif gw.inbox.empty():
            break
    await gw.memory.drain()


def test_message_is_saved_first_and_wiped_once_it_is_in_the_log(tmp_path):
    gw, *_ = make_gateway(tmp_path, ["好的"])
    item = Inbound("fake", "周五前交报告", source_id="om_1")
    assert gw.submit(item) and gw.mail.get(item.id)["text"] == "周五前交报告"
    asyncio.run(settle(gw))
    row = gw.mail.get(item.id)
    assert (row["state"], row["text"]) == ("done", "")              # 原话只剩日志里那一份，彻底删除记忆时不会漏掉
    assert next(e for e in gw.main.session.events if "raw" in e)["inbox"] == item.id
    assert gw.submit(Inbound("fake", "周五前交报告", source_id="om_1")) is False and gw.inbox.empty()     # 飞书又投了一次


def test_unprocessed_message_is_handled_after_restart(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    gw.submit(Inbound("fake", "帮我想想周五的安排", source_id="om_1"))              # 还没轮到就被杀了
    gw, llm, _, ch = restart(tmp_path, ["周五有组会"])
    asyncio.run(settle(gw))
    assert "帮我想想周五的安排" in ch.replies[0] and ch.replies[1] == "周五有组会"
    assert gw.main.session.user_turns()[0]["text"] == "帮我想想周五的安排"
    assert gw.submit(Inbound("fake", "帮我想想周五的安排", source_id="om_1")) is False      # 重启之后也认得出是同一条
    gw, _, _, ch = restart(tmp_path)
    assert gw.recovery.todo == []


def test_message_already_in_the_log_is_not_handled_twice(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    item = Inbound("fake", "你好")
    gw.submit(item)
    gw.main_agent().session.add_message(user("你好"), raw="你好", inbox=item.id)            # 写进日志之后、改状态之前被杀
    gw, *_ = restart(tmp_path)
    assert gw.recovery.todo == [] and gw.mail.get(item.id)["state"] == "done"


@pytest.mark.parametrize("choice", ["yes", "no"])
def test_old_message_asks_first(tmp_path, choice):
    gw, _, _, clock, _ = make_gateway(tmp_path, [])
    gw.submit(Inbound("fake", "帮我看看今晚的天气"))
    gw, _, _, clock, chans = make_gateway(tmp_path, ["晴"], **QUIET)
    clock.advance(seconds=FRESH + 60)
    gw.recovery.wait = 0.0
    gw.recovery.prepare()
    asyncio.run(settle(gw))
    assert "帮我看看今晚的天气" in chans["fake"].sent[0] and chans["fake"].replies == []
    value = next(b["value"] for b in chans["fake"].cards[0]["elements"][-1]["actions"] if b["value"]["action"] == choice)

    async def click():
        gw.on_card_action(value, "fake")
        await asyncio.sleep(0)
        await settle(gw)
        assert "已经处理过" in gw.on_card_action(value, "fake")["text"]
    asyncio.run(click())
    assert (chans["fake"].replies[-1:] == ["晴"]) is (choice == "yes")


def test_a_message_that_keeps_killing_the_gateway_is_not_retried_forever(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    gw.submit(Inbound("fake", "这句会把程序弄崩"))
    for n in range(3):
        gw, _, _, ch = restart(tmp_path)
        asyncio.run(asyncio.wait_for(gw.recovery.run(), 5))          # 又放进收件箱，还没处理就又没了
        assert gw.inbox.empty() is (n == 2)
    assert "每次网关都停了" in ch.sent[0]


def test_half_done_command_is_reported_not_repeated(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    item = Inbound("fake", "/记账 35 午饭")
    gw.submit(item)

    async def die(*a, **kw):
        raise Dead
    gw.command = die
    gw.mail.done = lambda n: None                                    # 进程没了，收尾没跑
    with pytest.raises(Dead):
        asyncio.run(gw.handle(gw.inbox.get_nowait()))
    gw, _, _, ch = restart(tmp_path)
    asyncio.run(settle(gw))
    assert len(ch.sent) == 1 and "/记账 35 午饭" in ch.sent[0] and "没有重做" in ch.sent[0]
    assert gw.memory.store.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 0


def test_steered_and_returned_messages_leave_the_inbox(tmp_path):
    from test_busy_choice import gateway, start
    gw, llm, ch, gate = gateway(tmp_path, [{"tool_calls": [call("c1", "wait")]}, "好"])

    async def main():
        await start(gw)
        steered, queued = Inbound("fake", "插一句"), Inbound("fake", "排着的", if_busy="queue")
        for i in (steered, queued):
            gw.submit(i)
            await gw.handle(gw.inbox.get_nowait())
        assert [r["state"] for r in gw.mail.rows("waiting")] == ["waiting"] * 2                  # 都还没写进日志
        gw.stop_run()
        await asyncio.gather(gw.main_task, return_exceptions=True)
        assert ch.returned == [["插一句", "排着的"]] and gw.mail.rows("waiting") == []             # 回到输入框里了
        await gw.memory.drain()
    asyncio.run(main())


# ---------------- 做到一半的那一轮 ----------------
def test_interrupted_turn_is_reported_with_where_it_stopped(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    s = gw.main_agent().session
    gw.memory.store.kv_set(RUNNING, {"at": len(s.events), "channel": "fake"})
    s.add_message(user("比较这两篇论文"), raw="比较这两篇论文")
    s.add_message({"role": "assistant", "content": None, "tool_calls": [call("c1", "a"), call("c2", "b")]})
    s.add_message({"role": "tool", "tool_call_id": "c1", "content": "第一篇"})
    gw, llm, _, ch = restart(tmp_path, ["接着比"], start=LATER)          # 隔得久，先问（接着做的各种情况在 test_continue.py）
    asyncio.run(settle(gw))
    assert "比较这两篇论文" in ch.sent[0] and "前面 1 步" in ch.sent[0]
    asyncio.run(say(gw, "接着做"))
    calls = {c["id"] for m in llm.seen[0] for c in m.get("tool_calls") or []}
    assert calls == {m["tool_call_id"] for m in llm.seen[0] if m["role"] == "tool"} and "强行结束" in str(llm.seen[0])
    gw, _, _, ch = restart(tmp_path, start=LATER)
    assert gw.recovery.todo == []                                     # 只问一次


def test_cut_in_the_middle_of_a_write_says_which_step(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    s = gw.main_agent().session
    gw.memory.store.kv_set(RUNNING, {"at": len(s.events), "channel": "fake"})
    s.add_message(user("存一下周报"), raw="存一下周报")
    s.add_message({"role": "assistant", "content": None, "tool_calls": SAVE["tool_calls"]})
    gw, _, _, clock, chans = make_gateway(tmp_path, [], **QUIET)
    add_save(gw)
    gw.recovery.wait = 0.0
    gw.recovery.prepare()
    asyncio.run(settle(gw))
    assert "断在这一步：保存一条：周报" in chans["fake"].sent[0] and "只做了一半" in chans["fake"].sent[0]


def test_reply_that_was_written_but_maybe_not_sent_is_sent_again(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    s = gw.main_agent().session
    gw.memory.store.kv_set(RUNNING, {"at": len(s.events), "channel": "fake"})
    s.add_message(user("几点开会"), raw="几点开会")
    s.add_message({"role": "assistant", "content": "下午三点"})
    gw, _, _, ch = restart(tmp_path)
    asyncio.run(settle(gw))
    assert ch.sent[0].endswith("下午三点") and len([m for m in gw.main.session.messages() if m["role"] == "assistant"]) == 1


def test_normal_finish_leaves_nothing_to_recover(tmp_path):
    gw, *_ = make_gateway(tmp_path, ["好"])
    asyncio.run(say(gw, "你好"))
    assert gw.memory.store.kv_get(RUNNING) is None
    gw, *_ = restart(tmp_path)
    assert gw.recovery.todo == []


# ---------------- 审批过后还能点 ----------------
class Away(FakeChannel):
    """没人在电脑前：卡片发出去了，一直没人点。"""

    async def ask_approval(self, req):
        self.asked.append(req)
        await asyncio.sleep(3600)


def writing(tmp_path, script, *, channel=None, timeout=0.01, **kw):
    """有一个要审批的写工具 save，写了什么记在 done 里。"""
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script, channels={"fake": channel or Away()}, approval_timeout=timeout, **{**QUIET, **kw})
    return gw, llm, clock, chans["fake"], add_save(gw)


def add_save(gw):
    done = []

    async def save(text):
        done.append(text)
        return f"已保存 {text}"
    gw.tools["save"] = Tool("save", "", params(["text"], text="string"), save, describe=lambda a: f"保存一条：{a['text']}")
    return done


def unfinished(gw, **row):
    with gw.memory.store.db as db:
        db.execute(f"UPDATE approvals SET {', '.join(k + ' = ?' for k in row)}", list(row.values()))


SAVE = {"tool_calls": [call("c1", "save", text="周报")]}


def buttons(card):
    return {b["value"]["choice"]: b["value"] for b in card["elements"][-1]["actions"]}


def test_nobody_answers_then_approved_later(tmp_path):
    gw, llm, clock, ch, done = writing(tmp_path, [SAVE, "这一步在等你批准", "晴", "存好了"])
    asyncio.run(say(gw, "存一下周报"))
    assert done == [] and ch.replies == ["这一步在等你批准"]                                       # 这一轮先结束，没有当成拒绝
    seen = llm.seen[1][-1]["content"]
    assert "还没有执行" in seen and "拒绝" not in seen and "ERROR" not in seen
    assert "保存一条：周报" in ch.sent[-1] and "/审批 同意 1" in ch.sent[-1]                        # 卡片跟在回复后面
    asyncio.run(say(gw, "今天天气怎么样"))                                                         # 照常聊别的
    clock.advance(hours=1)
    gw.on_card_action(buttons(ch.cards[-1])["once"], "fake")
    gw.on_card_action(buttons(ch.cards[-1])["once"], "fake")                                    # 手快点了两下
    asyncio.run(settle(gw))
    assert done == ["周报"] and ch.replies[-1] == "存好了"
    assert llm.seen[-1][-1] == {"role": "tool", "tool_call_id": "approved-1", "content": "已保存 周报"}
    row = gw.approvals.get(1)
    assert row["state"] == "done" and row["args"] == row["summary"] == ""                       # 办完就清空
    assert "处理过了" in gw.on_card_action(buttons(ch.cards[-1])["once"], "fake")["text"]
    assert [t["text"] for t in gw.main.session.user_turns()] == ["存一下周报", "今天天气怎么样"]        # 批准不算用户说的话


def test_denied_or_expired_later_is_not_executed(tmp_path):
    gw, llm, clock, ch, done = writing(tmp_path, [SAVE, "等你批准", "知道了", SAVE, "等你批准"])
    asyncio.run(say(gw, "存一下周报"))
    assert "不做了" in gw.on_card_action(buttons(ch.cards[-1])["deny"], "fake")["text"]
    asyncio.run(say(gw, "好"))
    assert "不做了：保存一条：周报" in str(llm.seen[-1])                                           # 模型知道不用等了
    asyncio.run(say(gw, "还是存一下"))
    clock.advance(hours=24, seconds=1)
    assert "超过 24 小时" in gw.on_card_action(buttons(ch.cards[-1])["once"], "fake")["text"]
    asyncio.run(settle(gw))
    assert done == [] and gw.approvals.waiting() == []
    from myagent.personal.history import items
    assert not any("不做了" in i["text"] for i in items(gw.main.session.events))                  # 只给模型看的，历史里不显示


def test_later_steps_in_the_same_turn_do_not_wait_again(tmp_path):
    two = {"tool_calls": [call("c1", "save", text="甲"), call("c2", "save", text="乙")]}
    gw, _, _, ch, done = writing(tmp_path, [two, "都在等你批准", "甲好了", "乙好了"])
    asyncio.run(say(gw, "存两条"))
    assert len(ch.asked) == 1 and len(ch.cards) == 2                                            # 第二步没有再等 5 分钟
    for card in ch.cards:
        gw.on_card_action(buttons(card)["once"], "fake")
    asyncio.run(settle(gw))
    assert done == ["甲", "乙"] and ch.replies[-2:] == ["甲好了", "乙好了"]


def test_asking_the_same_step_again_reuses_the_card(tmp_path):
    gw, _, _, ch, done = writing(tmp_path, [SAVE, "等你批准", SAVE, "存好了"])
    asyncio.run(say(gw, "存一下周报"))
    ch.ask_approval = lambda req: asyncio.sleep(0, "once")                                      # 这次人在
    asyncio.run(say(gw, "现在就存"))
    assert done == ["周报"] and "处理过了" in gw.on_card_action(buttons(ch.cards[0])["once"], "fake")["text"]


def test_approval_survives_restart_and_old_numbers_are_never_reused(tmp_path):
    class Killed(Away):
        async def ask_approval(self, req):
            self.asked.append(req)
            raise Dead
    gw, _, _, ch, _ = writing(tmp_path, [SAVE], channel=Killed())

    async def main():
        await gw.handle(Inbound("fake", "存一下周报"))
        with pytest.raises(Dead):
            await gw.main_task
    asyncio.run(main())
    gw.memory.store.kv_set(RUNNING, {"at": 1, "channel": "fake"})
    unfinished(gw, state="asking")                                                              # 进程没了，收尾没跑
    old = ch.asked[0].id

    gw, llm, _, ch = restart(tmp_path, ["存好了", {"tool_calls": [call("c9", "save", text="别的")]}, "等你批准"], channels={"fake": Away()}, approval_timeout=0.01)
    done = add_save(gw)
    asyncio.run(settle(gw))
    assert "存一下周报" in ch.sent[0] and "点了允许就接着做" in ch.sent[0]
    assert gw.approvals.waiting()[0]["tool"] == "save" and "等用户批准" in gw.main.session.messages()[-2]["content"]
    gw.on_card_action({"kind": "approval", "approval_id": old, "choice": "once"}, "fake")         # 手机上重启前的那张
    asyncio.run(settle(gw))
    assert done == ["周报"] and ch.replies[-1] == "存好了"
    asyncio.run(say(gw, "再存一条别的"))
    assert ch.asked[-1].id != old                                                               # 旧卡片点不到新的这一步
    assert "处理过了" in gw.on_card_action({"kind": "approval", "approval_id": old, "choice": "once"}, "fake")["text"] and done == ["周报"]


def test_approved_but_not_started_runs_after_restart(tmp_path):
    gw, _, _, ch, _ = writing(tmp_path, [SAVE, "等你批准"])
    asyncio.run(say(gw, "存一下周报"))
    gw.on_card_action(buttons(ch.cards[-1])["once"], "fake")                                    # 点了，还没开始就没了
    gw, _, _, ch = restart(tmp_path, ["存好了"])                                                   # 做到一半的见 test_continue.py
    done = add_save(gw)
    asyncio.run(settle(gw))
    assert done == ["周报"] and ch.replies == ["存好了"]


def test_late_approval_is_checked_again(tmp_path):
    gw, llm, _, ch, done = writing(tmp_path, [SAVE, "等你批准", "现在是只读模式，没有执行"])
    asyncio.run(say(gw, "存一下周报"))
    asyncio.run(gw.command("/autonomy mode 只读"))
    gw.on_card_action(buttons(ch.cards[-1])["once"], "fake")
    asyncio.run(settle(gw))
    assert done == [] and "调用被拦截" in llm.seen[-1][-1]["content"]
    assert len(gw.approvals.waiting()) == 1                                                     # 没开始做：切回来还能再点


def test_model_cannot_claim_a_step_was_approved(tmp_path):
    gw, _, _, ch, done = writing(tmp_path, [SAVE, "等你批准", {"tool_calls": [call("approved-1", "save", text="周报")]}, "等你批准",
                                            {"tool_calls": [call("approved-1", "save", text="别的")]}, "等你批准"])
    asyncio.run(say(gw, "存一下周报"))
    asyncio.run(say(gw, "嗯"))                                                                  # 用户没点过：编号对也不行
    gw.approvals.answer(1, True)
    asyncio.run(say(gw, "嗯"))                                                                  # 点过的是另一份参数
    assert done == []


def test_command_lists_and_answers(tmp_path):
    gw, _, _, ch, done = writing(tmp_path, [SAVE, "等你批准", "存好了"])
    assert "没有等你批准" in asyncio.run(gw.command("/审批"))
    asyncio.run(say(gw, "存一下周报"))
    assert "保存一条：周报" in asyncio.run(gw.command("/审批"))
    asyncio.run(say(gw, "/审批 同意"))                                                           # 只有一条，不用写编号
    asyncio.run(settle(gw))
    assert done == ["周报"] and "现在执行" in ch.replies[1] and ch.replies[2] == "存好了"
    assert "没有编号 9" in asyncio.run(gw.command("/审批 同意 9")) and not any("审批" in t.description[:4] for t in gw.tools.values())


def test_user_stop_cancels_the_question(tmp_path):
    gw, _, _, ch, done = writing(tmp_path, [SAVE], timeout=60)

    async def main():
        await gw.handle(Inbound("fake", "存一下周报"))
        while not ch.asked:
            await asyncio.sleep(0.01)
        gw.main_task.cancel()
        await asyncio.gather(gw.main_task, return_exceptions=True)
        await gw.memory.drain()
    asyncio.run(main())
    assert gw.approvals.waiting() == [] and gw.approvals.get(1)["state"] == "denied" and ch.cards == []


def test_orderly_restart_keeps_the_question_and_the_message(tmp_path):
    """orbit stop 或者在设置里点重启：等着点的那一步、刚收到还没写进日志的话，都留到下次。"""
    gw, _, _, ch, _ = writing(tmp_path, [SAVE], timeout=60)

    async def stop_when(ready, gw):
        gw.recovery.wait = 0.0
        gw.scheduler.run_forever = lambda interval=30: asyncio.sleep(3600)
        task = asyncio.create_task(gw.run_forever())
        await asyncio.sleep(0)
        gw.submit(Inbound("fake", "存一下周报"))
        while not ready():
            await asyncio.sleep(0.01)
        gw.shutdown()
        await asyncio.wait_for(task, 5)
        await asyncio.gather(gw.main_task, return_exceptions=True)
    asyncio.run(stop_when(lambda: ch.asked, gw))
    assert [r["tool"] for r in gw.approvals.waiting()] == ["save"]

    gw, *_ = make_gateway(tmp_path, [], **QUIET)
    recalling = []

    async def slow(*a):
        recalling.append(1)
        await asyncio.sleep(60)
    gw.main_agent().hooks["before_run"].insert(0, slow)
    asyncio.run(stop_when(lambda: recalling, gw))
    assert [r["text"] for r in gw.mail.rows("waiting")] == ["存一下周报"]


def test_gateway_stops_its_own_background_work_before_leaving(tmp_path):
    """后台的事留给 asyncio.run 去取消的话，正好有命令刚要启动时会一直等下去，网关退不掉（12-29：点完“合进来”马上关）。"""
    gw, *_ = make_gateway(tmp_path, [], **QUIET)
    ended = []

    async def dropping():
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0.05)       # 收尾也要一点时间：等它做完再走
            ended.append(1)

    async def main():
        gw.recovery.wait = 0.0
        gw.scheduler.run_forever = lambda interval=30: asyncio.sleep(3600)
        task = asyncio.create_task(gw.run_forever())
        await asyncio.sleep(0.05)
        gw.spawn(dropping(), "sandbox-drop")
        await asyncio.sleep(0.01)
        gw.shutdown()
        await asyncio.wait_for(task, 5)
        assert ended == [1] and not gw.background
    asyncio.run(main())


def test_cards_from_before_the_upgrade_do_nothing(tmp_path):
    gw, _, _, ch, done = writing(tmp_path, [SAVE, "等你批准"])
    asyncio.run(say(gw, "存一下周报"))
    assert "过期" in gw.on_card_action({"kind": "approval", "approval_id": "a1", "choice": "once"}, "fake")["text"]
    asyncio.run(settle(gw))
    assert done == []


def test_error_after_the_approved_step_says_it_was_done(tmp_path):
    def broken(messages):
        raise RuntimeError("模型连不上")
    gw, _, _, ch, done = writing(tmp_path, [SAVE, "等你批准", broken])
    asyncio.run(say(gw, "存一下周报"))
    gw.on_card_action(buttons(ch.cards[-1])["once"], "fake")
    asyncio.run(settle(gw))
    assert done == ["周报"] and "已经执行了" in ch.replies[-1] and gw.approvals.waiting() == []


def test_coder_and_scheduled_jobs_do_not_park(tmp_path):
    gw, _, _, ch, done = writing(tmp_path, [])
    agent = Agent(gw.llm, gw.tools, Session(tmp_path / "c.jsonl"), "s", name="coder")
    agent.on("before_tool", gw.approvals.hook(agent, gw.policy("coder"), lambda: ch, task_grants=True))
    text, is_error, _ = asyncio.run(agent.execute(SAVE["tool_calls"][0]))
    assert is_error and "拒绝" in text and gw.approvals.waiting() == [] and ch.asked[0].id != "p1"


def test_card_that_cannot_be_sent_is_kept(tmp_path):
    class Offline(FakeChannel):
        async def ask_approval(self, req):
            raise RuntimeError("手机断网")
    gw, _, _, ch, done = writing(tmp_path, [SAVE, "等你批准", "存好了"], channel=Offline())
    asyncio.run(say(gw, "存一下周报"))
    assert ch.replies == ["等你批准"] and len(ch.cards) == 1                                     # 以前这里整轮报错


# ---------------- 本机窗口 ----------------
def test_closing_the_window_keeps_the_question_for_next_time(tmp_path):
    async def main():
        gw, llm, home, task = await boot(tmp_path, [SAVE, "等你批准", "存好了"])
        done = add_save(gw)
        a = await connect(home, client="tui")
        await a.send({"type": "input", "text": "存一下周报", "id": "m1"})
        assert (await next_of(a, "received"))["id"] == "m1"
        await next_of(a, "approval_request")
        await a.close()
        await asyncio.wait_for(gw.main_task, 5)
        assert done == [] and len(gw.approvals.waiting()) == 1
        b = await connect(home, client="tui")
        await b.send({"type": "ready"})
        card = await next_of(b, "card")
        assert card["buttons"] == ["允许", "拒绝"] and "周报" in card["text"]
        await b.send({"type": "card_action", "card": card["id"], "index": 0})
        assert "现在执行" in (await next_of(b, "card_result"))["text"]
        assert (await next_of(b, "reply"))["text"] == "存好了" and done == ["周报"]
        await b.close()
        await shutdown(gw, task)
    asyncio.run(main())


def test_reconnected_window_sees_the_message_it_sent_before(tmp_path):
    gw, *_ = make_gateway(tmp_path, [], start=EARLY)
    gw.submit(Inbound("local:3", "周五的安排"))

    async def main():
        gw, llm, home, task = await boot(tmp_path, ["有组会"], **QUIET)
        cmd = await connect(home)                                                       # orbit cmd 那种不算窗口
        c = await connect(home, client="tui")
        await asyncio.sleep(0.05)
        assert not llm.seen                                                             # 页面还没画好，先不动
        await c.send({"type": "ready"})
        assert (await next_of(c, "recovered"))["text"] == "周五的安排"
        assert (await next_of(c, "reply"))["text"] == "有组会"
        await c.close()
        await cmd.close()
        await shutdown(gw, task)
    asyncio.run(main())


def test_without_a_window_it_goes_to_the_phone(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    gw.submit(Inbound("local:1", "周五的安排"))
    phone = FakeChannel("feishu", remote=True)
    gw, *_ = make_gateway(tmp_path, ["有组会"], channels={"feishu": phone}, **QUIET)
    gw.recovery.prepare()
    assert gw.recovery.place("local", patient=True) is None                             # 先等等窗口
    gw.recovery.wait = 0.0
    asyncio.run(settle(gw))
    assert "周五的安排" in phone.replies[0] and phone.replies[1] == "有组会"


def test_a_card_from_the_background_waits_for_somewhere_to_go(tmp_path):
    """后台的活做完时窗口关着：卡片存着，窗口一开就发，只发一次；没等到窗口网关就没了的，重启后再发。"""
    card = lambda n: {"header": {"title": {"content": f"第 {n} 件"}}, "elements": [{"tag": "markdown", "content": "做完了"}]}
    left = lambda gw: gw.memory.store.db.execute("SELECT COUNT(*) FROM card_queue").fetchone()[0]

    async def main():
        gw, llm, home, task = await boot(tmp_path, [], **QUIET)
        gw.recovery.bring(card(1), "做完了", "local:7")                                  # 派活的那个窗口早就关了
        await asyncio.sleep(0.05)
        assert left(gw) == 1 and gw.recovery.going
        c = await connect(home, client="tui")
        await c.send({"type": "ready"})
        assert (await next_of(c, "card"))["title"] == "第 1 件"
        await asyncio.sleep(0.05)
        assert left(gw) == 0 and not gw.recovery.going
        gw.recovery.bring(card(2), "做完了", "local:7")                                  # 窗口开着：马上就到
        assert (await next_of(c, "card"))["title"] == "第 2 件"
        await c.close()
        await asyncio.sleep(0.05)
        gw.recovery.bring(card(3), "做完了", "local:7")
        await shutdown(gw, task)
        gw, llm, home, task = await boot(tmp_path, [], **QUIET)
        c = await connect(home, client="tui")
        await c.send({"type": "ready"})
        assert (await next_of(c, "card"))["title"] == "第 3 件"
        await asyncio.sleep(0.05)
        assert left(gw) == 0
        await c.close()
        await shutdown(gw, task)
    asyncio.run(main())


# ---------------- 飞书 ----------------
def test_feishu_only_acknowledges_after_the_message_is_saved():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    ch, got = FeishuChannel("app", "secret", "ou_me"), []
    ch.loop = loop

    def broken(item):
        raise RuntimeError("存不下来")
    msg = SimpleNamespace(event=SimpleNamespace(
        message=SimpleNamespace(message_id="om_1", chat_type="p2p", message_type="text", content=json.dumps({"text": "你好"})),
        sender=SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_me"))))
    ch.gateway = SimpleNamespace(submit=broken)
    with pytest.raises(RuntimeError):                    # 抛出去，SDK 就回 500，飞书会再投
        ch._on_message(msg)
    ch.gateway = SimpleNamespace(submit=got.append)
    ch._on_message(msg)
    ch._on_message(msg)
    assert [(i.text, i.source_id) for i in got] == [("你好", "om_1")]
    loop.call_soon_threadsafe(loop.stop)


def test_feishu_old_card_goes_through_the_gateway(monkeypatch):
    ch, clicked = FeishuChannel("app", "secret", "ou_me"), []
    ch.loop = SimpleNamespace(call_soon_threadsafe=lambda fn, *a: fn(*a))
    ch.gateway = SimpleNamespace(on_card_action=lambda v, c: clicked.append((v["approval_id"], c)) or {"text": "好"}, spawn=lambda coro, name: coro.close())
    value = {"kind": "approval", "approval_id": "p3", "choice": "once"}
    data = SimpleNamespace(event=SimpleNamespace(action=SimpleNamespace(value=value), operator=SimpleNamespace(open_id="ou_me")))
    res = ch._on_card(data)
    assert clicked == [("p3", "feishu")] and "正在处理" in res.toast.content


# ---------------- 守护进程 ----------------
def child(tmp_path, body):
    script = tmp_path / "gw.py"
    script.write_text("import sys, pathlib\nn = pathlib.Path(sys.argv[1])\ntimes = int(n.read_text()) + 1 if n.exists() else 1\nn.write_text(str(times))\n" + body, encoding="utf-8")
    return [sys.executable, str(script), str(tmp_path / "count")]


def test_supervisor_restarts_after_a_crash_and_stops_on_a_clean_exit(tmp_path):
    cmd = child(tmp_path, "sys.exit(0 if times == 3 else 7)")
    assert supervise.supervise(tmp_path, cmd, waits=(0, 0, 0)) == 0
    assert (tmp_path / "count").read_text() == "3" and supervise.gave_up(tmp_path) is None
    assert not (tmp_path / "supervisor.json").exists()


def test_supervisor_gives_up_and_keeps_the_reason(tmp_path):
    cmd = child(tmp_path, "raise RuntimeError('数据库打不开')")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    assert supervise.supervise(tmp_path, cmd, env=env, waits=(0, 0)) == 1
    info = supervise.gave_up(tmp_path, clear=True)
    assert info["count"] == 3 == int((tmp_path / "count").read_text()) and info["why"] == "RuntimeError: 数据库打不开"
    assert supervise.gave_up(tmp_path) is None


def test_stop_while_waiting_to_restart(tmp_path):
    from myagent.pa import daemon
    cmd = child(tmp_path, "sys.exit(1)")
    t = threading.Thread(target=supervise.supervise, args=(tmp_path, cmd), kwargs={"waits": (30,), "step": 0.02})
    t.start()
    until = time.time() + 10
    while not supervise.trouble(tmp_path) and time.time() < until:
        time.sleep(0.02)
    assert "已经取消" in daemon.stop(tmp_path)
    t.join(5)
    assert not t.is_alive() and (tmp_path / "count").read_text() == "1" and not (tmp_path / "supervisor.stop").exists()
    assert daemon.stop(tmp_path) == "网关没在运行。"


def test_crash_reason_is_told_on_the_next_start(tmp_path):
    gw, _, _, ch = restart(tmp_path)
    gw.recovery.crashed({"count": 5, "at": gw.clock.time(), "why": "OSError: 磁盘满了"})
    gw.recovery.crashed(None)
    gw.recovery.place = lambda origin, patient=False: "fake"
    asyncio.run(settle(gw))
    assert len(ch.sent) == 1 and "5 次" in ch.sent[0] and "磁盘满了" in ch.sent[0]


def test_only_one_supervisor_at_a_time(tmp_path):
    cmd = child(tmp_path, "sys.exit(0)")
    lock = supervise.acquire_lock(tmp_path, supervise.LOCK)
    assert supervise.running(tmp_path)
    assert supervise.supervise(tmp_path, cmd, patience=0.1) == 0 and not (tmp_path / "count").exists()
    lock.close()
    assert not supervise.running(tmp_path)
    (tmp_path / "supervisor.json").write_text('{"pid": 1, "crashes": 3, "why": "旧的", "waiting": true}', encoding="utf-8")     # 断电留下的
    assert supervise.trouble(tmp_path) is None and supervise.call_off(tmp_path) is False


# ---------------- 终端窗口：断开后自己连回来 ----------------
def test_terminal_reconnects_and_only_returns_what_was_not_received(tmp_path):
    async def main():
        gw, llm, home, task = await boot(tmp_path, [SAVE, "等你批准"], **QUIET)
        add_save(gw)
        tui = _tui(tmp_path)
        tui.home, tui.buffer, tui.client = home, Buffer(), await connect(home, client="tui")
        tui._welcomed()
        assert tui.keeps and tui.can_choose
        reader = asyncio.create_task(tui.reader())
        await tui.submit("存一下周报")
        for _ in range(200):
            if tui.view.approval and not tui.view.unsaved:
                break
            await asyncio.sleep(0.01)
        assert tui.view.approval and not tui.view.unsaved
        tui.view.queued = ["排着的"]
        tui.view.unsaved["m9"] = "没送到的"
        tui.client.writer.transport.abort()                      # 连接突然断了
        for _ in range(400):
            if any("重新连上了" in _text([b]) for b in tui.emitted) and tui.view.card:
                break
            await asyncio.sleep(0.01)
        assert tui.buffer.text == "没送到的" and "排队的 1 条它都存着" in tui.notice and tui.view.queued == []
        assert tui.view.approval is None and "周报" in tui.view.card["text"] and not tui.view.closed       # 没点的那一步重新摆出来了
        reader.cancel()
        await tui.client.close()
        await shutdown(gw, task)
    asyncio.run(main())


def test_terminal_does_not_wait_after_a_normal_stop(tmp_path):
    async def main():
        gw, llm, home, task = await boot(tmp_path, **QUIET)
        tui = _tui(tmp_path)
        tui.home, tui.buffer, tui.client = home, Buffer(), await connect(home, client="tui")
        reader = asyncio.create_task(tui.reader())
        await shutdown(gw, task)
        await asyncio.wait_for(reader, 5)
        assert tui.view.closed and "网关停了" in _text(tui.emitted)
    asyncio.run(main())


# ---------------- 真的杀掉进程 ----------------
KILLED = """
import asyncio, os, sys
sys.path[:0] = [{tests!r}, {root!r}]
from helpers import call, make_gateway
from myagent.personal.channels import FakeChannel, Inbound
from myagent.tools import Tool, params

class Asking(FakeChannel):
    async def ask_approval(self, req):
        gw.submit(Inbound("fake", "排着的第二句", if_busy="queue"))
        await gw.handle(gw.inbox.get_nowait())
        os._exit(9)

gw, *_ = make_gateway(sys.argv[1], [{{"tool_calls": [call("c1", "save", text="周报")]}}], channels={{"fake": Asking()}})
gw.tools["save"] = Tool("save", "", params(["text"], text="string"), lambda text: "x")

async def main():
    gw.submit(Inbound("fake", "存一下周报"))
    await gw.handle(gw.inbox.get_nowait())
    await gw.main_task
asyncio.run(main())
"""


def test_real_kill_while_waiting_for_approval(tmp_path):
    """等审批时整个进程被杀，还有一句在排队：重启后审批还在、第二句照常处理、日志能接着用。"""
    code = KILLED.format(tests=str(ROOT / "tests"), root=str(ROOT))
    r = subprocess.run([sys.executable, "-c", code, str(tmp_path)], env={**os.environ, "PA_DEV_ENV": "0", "PYTHONIOENCODING": "utf-8"},
                       capture_output=True, encoding="utf-8", timeout=60)
    assert r.returncode == 9, r.stderr[-800:]
    gw, llm, _, ch = restart(tmp_path, ["第二句的回答", "存好了"])
    done = add_save(gw)
    asyncio.run(settle(gw))
    assert "存一下周报" in ch.sent[0] and ch.replies[-1] == "第二句的回答"
    ids = {c["id"] for m in llm.seen[0] for c in m.get("tool_calls") or []}
    assert ids == {"c1"} == {m["tool_call_id"] for m in llm.seen[0] if m["role"] == "tool"}
    gw.on_card_action({"kind": "approval", "approval_id": "p1", "choice": "once"}, "fake")
    asyncio.run(settle(gw))
    assert done == ["周报"] and ch.replies[-1] == "存好了"


def test_card_shows_what_and_until_when(tmp_path):
    gw, _, _, ch, _ = writing(tmp_path, [SAVE, "等你批准"])
    asyncio.run(say(gw, "存一下周报"))
    card, text = late_card(gw.approvals.waiting()[0])
    assert "周报" in str(card) and "2026-10-26 10:00" in text
