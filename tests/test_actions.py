"""D57 命令即工具：斜杠命令和模型工具共用一份定义；自然语言能做到斜杠命令能做的事。"""
import asyncio
from datetime import datetime

import pytest

from helpers import call, make_gateway, say
from myagent.personal.autonomy import AUTO, AUTO_WRITES, CONFIRM
from myagent.personal.gateway import COMMANDS
from eval.nl_intents import load_cases, run_cases, score_call
from myagent.llm import FakeLLM
from myagent.tools import ToolError


def test_every_action_is_a_tool_and_a_listed_command(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    listed = {c for c, _ in COMMANDS}
    for a in gw.actions.actions:
        if a.nl:
            assert a.name in gw.tools, a.name
        if a.command:
            assert a.command in listed, a.command                     # /help 和 pa 补全里看得到
        lvl = gw.autonomy.level(gw.tools[a.name], None, "main")[0] if a.nl else None
        if a.read_only:
            assert lvl == AUTO, a.name
        elif a.auto:
            assert a.name in AUTO_WRITES and lvl == AUTO, a.name
        else:
            assert lvl == CONFIRM, a.name                              # 撤销 / 取消这类要确认
    names = {a.name for a in gw.actions.actions} | set(gw.tools)
    assert AUTO_WRITES <= names                                         # 白名单里没有不存在的工具
    # 12-09 真实会话里答不上的三件事，现在都有工具了
    assert {"ledger_list", "ledger_undo", "reminder_list"} <= set(gw.tools)


def test_slash_and_tool_share_the_same_function(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=datetime(2026, 12, 9, 12, 0))

    async def scenario():
        assert "已记账" in await gw.command("/记账 18.98 中饭")
        await gw.tools["ledger_add"].call(amount=66.77, note="晚饭", date="昨天")
        slash = await gw.command("/记账 列表")
        tool = await gw.tools["ledger_list"].call()
        assert slash == tool and "总共 2 笔" in tool and "中饭" in tool and "晚饭" in tool
        assert "共 2 笔" in await gw.tools["ledger_summary"].call()
        assert "用法" in await gw.command("/记账")                       # 空参数：汇总 + 用法
        assert "已撤销" in await gw.command("/记账 undo #1")
        assert "没有编号为 #9" in await gw.tools["ledger_undo"].call(entry_id=9)
        assert "已设置每月预算：餐饮 1500" in await gw.tools["ledger_budget"].call(category="餐饮", amount=1500)
        assert "餐饮 1500" in await gw.command("/记账 预算")
        assert "预算金额要是数字" in await gw.command("/记账 预算 餐饮 很多")
        with pytest.raises(ToolError, match="月份格式"):                # 工具失败抛 ToolError，原文给模型看
            await gw.tools["ledger_summary"].call(month="12月")
    asyncio.run(scenario())


def test_natural_language_ledger_count_and_undo(tmp_path):
    """“到现在我记录了几笔账单？”“撤销刚才那笔”——12-08 真实会话里答不上来的两句。"""
    script = [
        {"content": None, "tool_calls": [call("1", "ledger_list")]},
        "你一共记了 2 笔。",
        {"content": None, "tool_calls": [call("2", "ledger_undo")]},
        "撤销了最近那笔。",
    ]
    gw, llm, memory, clock, channels = make_gateway(tmp_path, script, approvals=["once"],
                                                    start=datetime(2026, 12, 9, 12, 0))
    asyncio.run(gw.command("/记账 18.98 中饭"))
    asyncio.run(gw.command("/记账 66.77 晚饭"))
    asyncio.run(say(gw, "到现在我记录了几笔账单？"))
    tool_msg = [m for m in gw.main_agent().session.messages() if m.get("role") == "tool"][0]
    assert "总共 2 笔" in tool_msg["content"]
    asyncio.run(say(gw, "刚才那笔记错了，撤销掉"))
    assert len(channels["fake"].asked) == 1                            # 物理删除：要审批
    assert memory.store.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == 1


def test_space_switch_tool_takes_effect_after_the_run(tmp_path):
    script = [{"content": None, "tool_calls": [call("1", "space_switch", space="生活")]}, "好，切到生活了。"]
    gw, llm, memory, *_ = make_gateway(tmp_path, script)
    assert gw.current_space() == "study"
    asyncio.run(say(gw, "切到生活空间"))
    assert gw.current_space() == "life"
    events = gw.main_agent().session.events
    switch_idx = max(i for i, e in enumerate(events) if e["type"] == "space_switch")
    last_msg_idx = max(i for i, e in enumerate(events) if e["type"] == "message")
    assert switch_idx > last_msg_idx                                   # 这一轮的消息都在切换之前
    assert events[switch_idx]["space"] == "life"
    assert "▶ 生活" in asyncio.run(gw.command("/space"))
    assert "空间只有" in asyncio.run(gw.command("/space 私密"))


def test_task_and_brief_actions(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=datetime(2026, 12, 9, 9, 0))

    async def scenario():
        assert "进行中的任务" in await gw.tools["task_list"].call()
        assert "用法" in await gw.command("/task done")
        assert "没有发过早报" in await gw.tools["brief_show"].call()
        assert await gw.deliver_fixed_brief("morning", "## 早报\n- 1 一篇论文", [])
        assert "一篇论文" in await gw.command("/brief show")
        assert "一篇论文" in await gw.tools["brief_show"].call(date="2026-12-09")
        assert "没有进行中的行程" in await gw.tools["trip_show"].call()
        assert "找不到行程" in await gw.command("/trip show nope")
    asyncio.run(scenario())


def test_nl_intent_eval_runs_offline(tmp_path):
    """评测脚本本身的回归：用 FakeLLM 模拟模型的第一步，算分逻辑和工具表都能跑通。"""
    cases = load_cases()
    assert len(cases) >= 30 and len({c["id"] for c in cases}) == len(cases)
    (tmp_path / "gw").mkdir()
    gw, *_ = make_gateway(tmp_path / "gw", [])
    names = set(gw.tools)
    notes = {"list_notes", "read_note", "search_notes"}                 # 配了学习目录才有；评测网关里没配
    for c in cases:
        assert set(c["expect"]) <= names | notes, c["id"]              # 期望的工具都真实存在

    def answer(messages):
        text = messages[-1]["content"]
        case = next(c for c in cases if c["text"] == text)
        return {"content": None, "tool_calls": [call("x", case["expect"][0], **(case.get("args") or {}))]}
    llm = FakeLLM(script=[answer] * len(cases))
    res = asyncio.run(run_cases(llm, cases, tmp_path / "eval"))
    assert res["tool_acc"] == 1 and res["args_acc"] == 1
    assert not score_call({"id": "x", "expect": ["ledger_add"], "args": {"amount": 32}},
                          {"name": "ledger_add", "args": {"amount": "33"}})["args_ok"]
    assert not score_call({"id": "x", "expect": ["ledger_add"]}, None)["tool_ok"]
