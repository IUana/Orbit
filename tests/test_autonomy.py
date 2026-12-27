"""D47：三档自主权。覆盖只能调严；只读建议档不能放开；/autonomy 能解释每个工具的档位。"""
import asyncio
from types import SimpleNamespace

from helpers import call, make_gateway, say
from myagent.personal.autonomy import Autonomy
from myagent.personal.scheduler import Job


def _tool(name, read_only=False):
    return SimpleNamespace(name=name, read_only=read_only)


def _agent(tainted=False):
    return SimpleNamespace(run_state={"tainted": tainted}, session=SimpleNamespace(holds_external=lambda: False))


def test_builtin_levels_match_old_policies():
    main = Autonomy()
    main.ext_auto = {"ledger_add"}          # 记账是扩展的工具，档位由扩展登记（D83）
    pol = main.policy("main")
    assert pol(_tool("memory_search", True), {}, _agent())[0] == "allow"
    assert pol(_tool("core_memory_append"), {}, _agent())[0] == "allow"
    assert pol(_tool("core_memory_append"), {}, _agent(tainted=True))[0] == "ask"
    assert pol(_tool("delegate_coding"), {}, _agent())[0] == "ask"
    assert pol(_tool("ledger_add"), {}, _agent())[0] == "allow"
    sug = Autonomy().policy("suggest")
    assert sug(_tool("memory_search", True), {}, _agent())[0] == "allow"
    assert sug(_tool("core_memory_append"), {}, _agent())[0] == "deny"
    coder = Autonomy().policy("coder")
    assert coder(_tool("edit_file"), {}, _agent())[0] == "allow"
    assert coder(_tool("run_shell"), {}, _agent())[0] == "ask"


def test_overrides_only_tighten(tmp_path):
    path = tmp_path / "autonomy.toml"
    path.write_text('[tools]\nmemory_search = "confirm"\nwrite_note = "deny"\n'
                    'delegate_coding = "auto"\ncore_memory_append = "auto"\ncron_add = "yolo"\n', encoding="utf-8")
    a = Autonomy.load(path)
    main, sug = a.policy("main"), a.policy("suggest")
    assert main(_tool("memory_search", True), {}, _agent())[0] == "ask"
    assert main(_tool("write_note"), {}, _agent())[0] == "deny"
    assert main(_tool("delegate_coding"), {}, _agent())[0] == "ask"                 # 往松了调被忽略
    assert main(_tool("core_memory_append"), {}, _agent(tainted=True))[0] == "ask"  # tainted 规则不能被覆盖掉
    assert sug(_tool("write_note"), {}, _agent())[0] == "deny"
    tools = {n: _tool(n, n == "memory_search") for n in ("memory_search", "write_note", "delegate_coding", "cron_add")}
    text = a.describe(tools)
    assert "delegate_coding = auto（只能调严" in text and "cron_add = 'yolo'" in text
    assert "memory_search*" in text


def test_broken_toml_falls_back_to_builtin(tmp_path):
    path = tmp_path / "autonomy.toml"
    path.write_text("[tools\nbroken", encoding="utf-8")
    a = Autonomy.load(path)
    assert a.policy("main")(_tool("memory_search", True), {}, _agent())[0] == "allow"
    assert "解析失败" in a.describe({})


def test_gateway_uses_overrides_and_reload(tmp_path):
    script = [{"tool_calls": [call("c1", "memory_search", query="评测")]}, "查到了", "又查了一次"]
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script, approvals=["deny"])
    (gw.cfg.home / "autonomy.toml").write_text('[tools]\nmemory_search = "confirm"\n', encoding="utf-8")
    assert "memory_search" in asyncio.run(gw.command("/autonomy reload"))
    asyncio.run(say(gw, "查一下评测"))
    tool_msg = llm.seen[1][-1]
    assert tool_msg["role"] == "tool" and "拒绝" in tool_msg["content"]   # 改成需确认，被审批拒绝


def test_suggest_mode_denies_writes_in_cron_even_with_override(tmp_path):
    script = [{"tool_calls": [call("c1", "core_memory_append", label="current_focus", content="写点东西")]},
              "NO_REPLY"]
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script)
    (gw.cfg.home / "autonomy.toml").write_text('[tools]\ncore_memory_append = "auto"\n', encoding="utf-8")
    asyncio.run(gw.command("/autonomy reload"))
    job = Job(name="t", prompt="检查一下", kind="every", minutes=60, id="t1")
    asyncio.run(gw.jobs.run(job))
    tool_msg = llm.seen[1][-1]
    assert "只读建议档" in tool_msg["content"]
    assert "写点东西" not in memory.store.block("current_focus")["value"]
