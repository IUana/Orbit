"""coding agent 内核的测试：原手册的 11 个测试改成 async，再加上 steering、取消和 system prompt 落日志。"""
import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from myagent.agent import Agent
from myagent.compaction import find_cut
from myagent.llm import FakeLLM
from myagent.prompt import build_system_prompt, load_skills
from myagent.session import Session
from myagent.tools import Tool, make_tools, params


def call(id_, name, **args):
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def make(tmp, script, **kw):
    cwd = Path(tmp)
    llm = FakeLLM(script)
    agent = Agent(llm, make_tools(cwd), Session(cwd / "s.jsonl"), "sys", **kw)
    return agent, llm, cwd


def test_loop_write_edit_read():
    with tempfile.TemporaryDirectory() as tmp:
        agent, llm, cwd = make(tmp, [
            {"content": None, "tool_calls": [call("1", "write_file", path="a.py", content="x = 1\nprint(x)\n")]},
            {"content": None, "tool_calls": [call("2", "edit_file", path="a.py", old_text="x = 1", new_text="x = 2")]},
            {"content": None, "tool_calls": [call("3", "read_file", path="a.py")]},
            {"content": "完成"},
        ])
        assert asyncio.run(agent.run("改一下")) == "完成"
        assert (cwd / "a.py").read_text(encoding="utf-8") == "x = 2\nprint(x)\n"
        last_request = llm.seen[-1]
        assert last_request[-1]["role"] == "tool" and "x = 2" in last_request[-1]["content"]
        assert [m["tool_call_id"] for m in last_request if m["role"] == "tool"] == ["1", "2", "3"]


def test_errors_go_back_to_model():
    with tempfile.TemporaryDirectory() as tmp:
        bad_json = {"id": "b", "type": "function", "function": {"name": "read_file", "arguments": "{oops"}}
        agent, llm, _ = make(tmp, [
            {"content": None, "tool_calls": [
                bad_json, call("u", "nope"), call("m", "edit_file", path="missing.py", old_text="a", new_text="b"),
                call("o", "read_file", path="../../etc/passwd"), call("t", "read_file", wrong_arg="x")]},
            {"content": "ok"},
        ])
        assert asyncio.run(agent.run("go")) == "ok"
        results = [m["content"] for m in llm.seen[-1] if m["role"] == "tool"]
        assert len(results) == 5 and all(r.startswith("[ERROR]") for r in results)
        assert "JSON" in results[0] and "未知工具" in results[1] and "工作区之外" in results[3]


def test_edit_requires_unique_match():
    with tempfile.TemporaryDirectory() as tmp:
        tools = make_tools(Path(tmp))
        (Path(tmp) / "f.txt").write_text("a\na\n", encoding="utf-8")
        with pytest.raises(Exception, match="不唯一"):
            tools["edit_file"].run(path="f.txt", old_text="a", new_text="b")


def test_shell_runs_and_reports_exit_code():
    with tempfile.TemporaryDirectory() as tmp:
        out = asyncio.run(make_tools(Path(tmp))["shell"].call(command="echo 你好"))
        assert "你好" in out and "[exit code 0]" in out


def test_truncated_reply_does_not_execute():
    with tempfile.TemporaryDirectory() as tmp:
        agent, llm, cwd = make(tmp, [{"content": "ok"}])
        asyncio.run(agent.run_tools([call("1", "write_file", path="x.txt", content="hi")], truncated=True))
        assert not (cwd / "x.txt").exists()


def test_interrupt_records_missing_results():
    with tempfile.TemporaryDirectory() as tmp:
        agent, llm, _ = make(tmp, [])

        def boom(tool, args):
            raise KeyboardInterrupt
        agent.on("before_tool", boom)
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(agent.run_tools([call("1", "read_file", path="a"), call("2", "read_file", path="b")]))
        tool_msgs = [m for m in agent.session.messages() if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["1", "2"]


def test_cancel_records_missing_results():
    """/stop 走的是 Task.cancel()：正在跑的工具和后面没跑的工具都要补上结果。"""
    with tempfile.TemporaryDirectory() as tmp:
        agent, llm, _ = make(tmp, [{"content": None, "tool_calls": [call("1", "slow"), call("2", "slow")]}])

        async def slow():
            await asyncio.sleep(10)
            return "never"
        agent.tools["slow"] = Tool("slow", "", params([]), slow, read_only=True)

        async def scenario():
            task = asyncio.create_task(agent.run("go"))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        asyncio.run(scenario())
        tool_msgs = [m for m in agent.session.messages() if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["1", "2"]
        assert all("用户中断" in m["content"] for m in tool_msgs)


def test_before_tool_hook_blocks_sync_and_async():
    with tempfile.TemporaryDirectory() as tmp:
        agent, llm, cwd = make(tmp, [
            {"content": None, "tool_calls": [call("1", "write_file", path="x.txt", content="hi")]},
            {"content": "blocked"},
        ])

        async def deny(tool, args):
            await asyncio.sleep(0)
            return None if tool.read_only else "no writes"
        agent.on("before_tool", deny)
        asyncio.run(agent.run("go"))
        assert not (cwd / "x.txt").exists()
        assert "no writes" in llm.seen[-1][-1]["content"]


def test_max_steps():
    with tempfile.TemporaryDirectory() as tmp:
        script = [{"content": None, "tool_calls": [call(str(i), "read_file", path="a")]} for i in range(5)]
        agent, _, _ = make(tmp, script, max_steps=3)
        assert "max_steps" in asyncio.run(agent.run("loop"))


def test_compaction_and_resume():
    with tempfile.TemporaryDirectory() as tmp:
        script = [{"content": None, "tool_calls": [call(str(i), "read_file", path="a")]} for i in range(3)]
        script.append({"content": "done"})
        agent, llm, cwd = make(tmp, script, reserve_tokens=0, keep_tokens=10)
        agent.llm.context_window = 50
        asyncio.run(agent.run("第一个问题 " * 20))
        assert any(e["type"] == "compaction" for e in agent.session.events)
        resumed = Session(cwd / "s.jsonl")
        assert resumed.messages() == agent.session.messages()
        assert resumed.messages()[0]["content"].startswith("<summary>")
        assert resumed.system_prompt() == "sys"   # system prompt 也能从日志还原


def test_cut_never_splits_tool_pair():
    msgs = [{"role": "user", "content": "u" * 100},
            {"role": "assistant", "content": None, "tool_calls": [call("1", "read_file", path="a")]},
            {"role": "tool", "tool_call_id": "1", "content": "r" * 100},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a"}]
    assert msgs[find_cut(msgs, keep_tokens=60)]["role"] == "user"


def test_prompt_includes_agents_md_and_skills():
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        (cwd / "AGENTS.md").write_text("用 pytest 跑测试", encoding="utf-8")
        skill = cwd / ".myagent" / "skills" / "review"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: review\ndescription: 代码审查清单\n---\n正文", encoding="utf-8")
        prompt = build_system_prompt(cwd, load_skills(cwd))
        assert "用 pytest 跑测试" in prompt and "review: 代码审查清单" in prompt and "正文" not in prompt


# ---------------- 新增：steering ----------------
def test_steering_skips_unstarted_calls_and_lands_after_tool_results():
    with tempfile.TemporaryDirectory() as tmp:
        agent, llm, cwd = make(tmp, [
            {"content": None, "tool_calls": [call("1", "note"), call("2", "read_file", path="a")]},
            {"content": "改成 B 了"},
        ])
        agent.tools["note"] = Tool("note", "", params([]), lambda: agent.steer("算了，改成 B") or "ok", read_only=True)
        assert asyncio.run(agent.run("做 A")) == "改成 B 了"
        req = llm.seen[-1]
        tools = [m for m in req if m["role"] == "tool"]
        assert tools[0]["content"] == "ok" and "已跳过" in tools[1]["content"]   # 第二个调用没执行
        assert req[-1] == {"role": "user", "content": "算了，改成 B"}           # 插话排在所有 tool 结果之后


def test_steer_during_final_answer_continues_run():
    with tempfile.TemporaryDirectory() as tmp:
        interim = []

        def first(messages):
            agent.steer("再补一句")
            return {"content": "第一段回答"}
        agent, llm, _ = make(tmp, [first, {"content": "补充完毕"}])
        agent.on("event", lambda t, d: interim.append(d["text"]) if t == "interim_reply" else None)
        assert asyncio.run(agent.run("问题")) == "补充完毕"
        assert interim == ["第一段回答"]


def test_run_end_hook_runs_even_when_cancelled():
    with tempfile.TemporaryDirectory() as tmp:
        agent, llm, _ = make(tmp, [{"content": None, "tool_calls": [call("1", "slow")]}])

        async def slow():
            await asyncio.sleep(10)
        agent.tools["slow"] = Tool("slow", "", params([]), slow, read_only=True)
        ended = []
        agent.on("run_end", lambda a, start: ended.append(start))

        async def scenario():
            task = asyncio.create_task(agent.run("go"))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        asyncio.run(scenario())
        assert ended == [1]   # 起点是 system_prompt 事件之后