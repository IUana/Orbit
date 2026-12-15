"""D45：每次模型调用记 token 用量；run span 关联会话文件和事件区间；/trace replay 从会话日志回放。"""
import asyncio
from types import SimpleNamespace

from helpers import Router, call, make_gateway, say
from myagent.llm import OpenAICompatLLM


def _main_trace(gw):
    return next(t for t in gw.tracer.recent_traces(20) if t["kind"] == "run")["trace_id"]


def test_usage_rows_carry_caller_and_trace_id(tmp_path):
    router = Router(extract=[{"facts": ["用户在准备注入评测"]}])
    gw, llm, memory, clock, chans = make_gateway(tmp_path, ["好的，记住了。"], router)
    asyncio.run(say(gw, "我在准备注入评测"))
    tid = _main_trace(gw)
    rows = memory.store.usage_rows()
    callers = {r["caller"] for r in rows}
    assert {"main", "bg"} <= callers
    main_rows = [r for r in rows if r["caller"] == "main"]
    assert main_rows[0]["trace_id"] == tid and main_rows[0]["prompt_tokens"] > 0
    assert all(r["estimated"] == 1 for r in rows)        # FakeLLM 只能粗估，要标出来
    # 后台记忆抽取在 run 里被 spawn，继承同一个 trace：这次对话的总成本能按 trace 汇总
    assert any(r["caller"] == "bg" and r["trace_id"] == tid for r in rows)


def test_shared_llm_object_is_labeled_once(tmp_path):
    gw, llm, memory, *_ = make_gateway(tmp_path, [])
    assert gw.quarantine_llm is memory.llm                # 没单独配隔离分读器
    asyncio.run(memory.llm.complete([{"role": "user", "content": "工作交接单"}]))
    assert [r["caller"] for r in memory.store.usage_rows()] == ["bg"]


def test_trace_replay_reads_session_slice(tmp_path):
    script = [
        {"tool_calls": [call("c1", "memory_search", query="注入评测")]},
        "你之前说过在准备注入评测。",
        "第二轮的回复",
    ]
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script)
    asyncio.run(say(gw, "我之前说过什么评测？"))
    tid = _main_trace(gw)
    asyncio.run(say(gw, "第二个问题"))
    out = asyncio.run(gw.command(f"/trace replay {tid}"))
    assert "我之前说过什么评测" in out and "memory_search" in out and "你之前说过在准备注入评测" in out
    assert "第二个问题" not in out                          # 只回放这一次 run 的区间
    assert "main" in out and "token" in out
    assert "找不到" not in asyncio.run(gw.command("/trace"))
    assert "没有关联" in asyncio.run(gw.command("/trace replay tr-nope"))


def test_openai_compat_reports_real_usage_and_survives_callback_errors():
    llm = OpenAICompatLLM.__new__(OpenAICompatLLM)
    llm.model, llm.context_window = "deepseek-chat", 128_000

    async def create(**kw):
        return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30),
                               choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])
    llm.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    seen = []
    llm.on_usage = seen.append
    assert asyncio.run(llm.complete([{"role": "user", "content": "hi"}])) == "ok"
    assert seen == [{"model": "deepseek-chat", "kind": "complete", "prompt_tokens": 120,
                     "completion_tokens": 30, "estimated": False}]

    def boom(_):
        raise RuntimeError("db locked")
    llm.on_usage = boom
    assert asyncio.run(llm.complete([{"role": "user", "content": "hi"}])) == "ok"   # 记账失败不影响调用
