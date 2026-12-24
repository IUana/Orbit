"""D82 执行轨迹页：时间线、每一步对上会话日志、等审批 / 中断 / 被拦下的都看得见、老记录估算、正在运行、轮转后不张冠李戴。"""
import asyncio
import json
from pathlib import Path

import pytest

from helpers import call, make_gateway, say
from myagent.personal import trace_view as tv
from myagent.personal.channels import FakeChannel, Inbound
from myagent.tools import Tool, ToolError, params

DESKTOP = Path(__file__).parent.parent / "desktop" / "renderer"


def ask(gw, type_, **kw):
    return asyncio.run(gw.trace_request({"type": type_, "req": 7, **kw}))


def setup(tmp_path, script, approvals=()):
    ch = FakeChannel(approvals=approvals)
    gw, llm, memory, clock, _ = make_gateway(tmp_path, script, channels={"fake": ch})

    def boom():
        raise ToolError("没有这个文件")
    gw.tools["ping"] = Tool("ping", "", params([], city="string"), lambda city="": f"pong {city}", read_only=True)
    gw.tools["boom"] = Tool("boom", "", params([]), boom, read_only=True)
    gw.tools["wipe"] = Tool("wipe", "", params([]), lambda: "wiped")      # 不是只读：要审批
    gw.main = None
    return gw, memory, clock


def parts(row):
    return dict(row["parts"])


def test_one_turn_shows_every_step_with_its_content(tmp_path):
    gw, memory, _ = setup(tmp_path, [
        {"content": "先查两个城市", "tool_calls": [call("1", "ping", city="上海"), call("2", "ping", city="北京")]},
        {"content": None, "tool_calls": [call("3", "boom")]}, "查完了"])
    asyncio.run(say(gw, "帮我看看两个城市"))
    out = ask(gw, "trace_overview")
    row = out["traces"][0]
    assert out["req"] == 7 and (row["title"], row["kind_label"], row["status"], row["tools"], row["errors"]) == ("帮我看看两个城市", "对话", "ok", 3, 1)
    assert row["tokens"] > 0
    d = ask(gw, "trace_detail", id=row["id"])
    by = [(s["kind"], s["label"], s["status"], s["depth"]) for s in d["spans"] if s["kind"] != "memory"]
    assert by == [("run", "对话", "ok", 0), ("step", "模型第 1 步", "ok", 1), ("tool", "ping", "ok", 1), ("tool", "ping", "ok", 1),
                  ("step", "模型第 2 步", "ok", 1), ("tool", "boom", "error", 1), ("step", "模型第 3 步", "ok", 1)]
    tools = [s for s in d["spans"] if s["kind"] == "tool"]
    assert "上海" in parts(tools[0])["参数"] and parts(tools[0])["结果"] == "pong 上海"      # 同名工具按顺序对上
    assert parts(tools[1])["结果"] == "pong 北京" and "没有这个文件" in parts(tools[2])["结果"]
    first = next(s for s in d["spans"] if s["kind"] == "step")
    assert parts(first)["说了什么"] == "先查两个城市" and parts(first)["决定调用"] == "ping、ping"
    assert d["input"] == "帮我看看两个城市" and d["reply"] == "查完了" and d["why"] == "" and d["session"].startswith("main-")
    assert any(s["kind"] == "memory" and s["label"] == "抽取事实" for s in d["spans"])      # 回复后的后台整理挂在同一轮下面
    assert {u["caller"] for u in d["usage"]} and all(u["calls"] for u in d["usage"])
    assert all(s["offset_ms"] >= 0 and s["duration_ms"] >= 0 for s in d["spans"])
    json.dumps(d)


def test_waiting_for_approval_and_refusals_are_visible(tmp_path):
    gw, *_ = setup(tmp_path, [{"content": None, "tool_calls": [call("1", "wipe")]}, {"content": None, "tool_calls": [call("2", "wipe")]}, "好"],
                   approvals=["once", "deny"])
    ch, answer = gw.channels["fake"], gw.channels["fake"].ask_approval

    async def think_first(req):
        await asyncio.sleep(0.03)
        return await answer(req)
    ch.ask_approval = think_first
    asyncio.run(say(gw, "清掉"))
    d = ask(gw, "trace_detail", id=ask(gw, "trace_overview")["traces"][0]["id"])
    got = [(s["kind"], s["status"], parts(s).get("你的选择") or parts(s).get("结果")) for s in d["spans"] if s["kind"] in ("approval", "tool")]
    assert got[0] == ("approval", "ok", "允许了一次") and got[1] == ("tool", "ok", "wiped")
    assert got[2] == ("approval", "ok", "拒绝了") and got[3][:2] == ("tool", "blocked") and "拒绝" in got[3][2]
    assert {x["key"]: x["ms"] for x in d["share"]}["approval"] >= 40                  # 等你点头的时间单独算，不混进模型耗时


def test_running_then_interrupted(tmp_path):
    gw, *_ = setup(tmp_path, [{"content": None, "tool_calls": [call("1", "slow")]}, "不会到这"])

    async def main():
        gw.tools["slow"] = Tool("slow", "", params([]), lambda: asyncio.sleep(60), read_only=True)
        gw.main = None
        await gw.handle(Inbound("fake", "跑个慢的"))
        await asyncio.sleep(0.05)
        live = await gw.trace_request({"type": "trace_overview"})
        one = await gw.trace_request({"type": "trace_detail", "id": live["traces"][0]["id"]})
        gw.stop_run()
        await asyncio.gather(gw.main_task, return_exceptions=True)
        return live["traces"][0], one
    row, one = asyncio.run(main())
    assert row["status"] == "running" and row["title"] == "跑个慢的" and "还在运行" in one["why"]
    done = ask(gw, "trace_overview")["traces"][0]
    assert done["id"] == row["id"] and done["status"] == "cancelled" and gw.tracer.open == {}
    d = ask(gw, "trace_detail", id=row["id"])
    assert [s["status"] for s in d["spans"] if s["kind"] == "tool"] == ["cancelled"]        # 没跑完的工具也留着


def write(gw, *recs):
    for r in recs:
        gw.tracer._write_span({"trace_id": "tr-x", "parent_span_id": None, "status": "ok", "duration_ms": 0.0, **r})


def test_old_records_without_model_time_are_estimated(tmp_path):
    gw, _, clock = setup(tmp_path, [])
    t = clock.time()
    write(gw, {"span_id": "s1", "parent_span_id": "r", "kind": "step", "name": "step:1", "ts": t},
          {"span_id": "t1", "parent_span_id": "r", "kind": "tool", "name": "ping", "ts": t + 5, "duration_ms": 1000.0, "attrs": {"args": "{}", "preview": "pong"}},
          {"span_id": "s2", "parent_span_id": "r", "kind": "step", "name": "step:2", "ts": t + 5},
          {"span_id": "r", "kind": "run", "name": "main", "ts": t + 8, "duration_ms": 8000.0, "attrs": {"input": "以前的一轮"}})
    d = ask(gw, "trace_detail", id="tr-x")
    assert [(s["label"], s["duration_ms"], s["estimated"]) for s in d["spans"] if s["kind"] == "step"] == [
        ("模型第 1 步", 4000.0, True), ("模型第 2 步", 3000.0, True)]
    assert {x["key"]: x["ms"] for x in d["share"]} == {"step": 7000, "tool": 1000}
    assert "没有关联的会话区间" in d["why"] and parts(d["spans"][2])["结果"] == "pong"       # 会话日志没有就用轨迹里的预览


def test_routine_checks_are_folded_unless_they_failed(tmp_path):
    gw, _, clock = setup(tmp_path, [])
    t = clock.time()
    write(gw, {"trace_id": "a", "span_id": "a", "kind": "cron", "name": "heartbeat", "ts": t},
          {"trace_id": "b", "span_id": "b", "kind": "card", "name": "brief_feedback", "ts": t + 1},
          {"trace_id": "c", "span_id": "c", "kind": "cron", "name": "heartbeat", "ts": t + 2, "status": "error", "error": "超时"},
          {"trace_id": "d", "span_id": "d", "kind": "cron", "name": "morning-brief", "ts": t + 3})
    out = ask(gw, "trace_overview")
    assert [(r["id"], r["title"]) for r in out["traces"]] == [("d", "早报"), ("c", "例行巡检")] and out["hidden"] == 2
    assert len(ask(gw, "trace_overview", routine=True)["traces"]) == 4
    assert [r["id"] for r in ask(gw, "trace_overview", show="error")["traces"]] == ["c"]
    assert ask(gw, "trace_overview", show="chat")["traces"] == []
    page = ask(gw, "trace_overview", routine=True, limit=1)
    assert len(page["traces"]) == 1 and page["more"]
    assert ask(gw, "trace_overview", show="x")["type"] == "error" and ask(gw, "trace_detail", id="没有")["type"] == "error"


def test_rotated_or_outside_session_files_are_not_shown(tmp_path):
    gw, _, clock = setup(tmp_path, ["好"])
    asyncio.run(say(gw, "第一句"))
    spans = gw.tracer.all_spans()
    root = next(s for s in spans if s["kind"] == "run")
    assert tv.session_events(gw.cfg.home, spans)[1]
    assert "对不上" in tv.session_events(gw.cfg.home, [{**root, "ts": root["ts"] + 9999}])[2]       # 日志轮转后区间指到了别的内容
    (tmp_path / "secret.jsonl").write_text("{}", encoding="utf-8")
    bad = {**root, "attrs": {"session": "../secret.jsonl", "events": [0, 1]}}
    assert tv.session_events(gw.cfg.home, [bad])[1] is None


def test_long_output_is_clipped_and_page_never_writes(tmp_path):
    gw, memory, _ = setup(tmp_path, [{"content": None, "tool_calls": [call(str(i), "ping", city="长" * 5000) for i in range(80)]}, "好"])
    asyncio.run(say(gw, "很长"))
    before = memory.store.db.total_changes
    d = ask(gw, "trace_detail", id=ask(gw, "trace_overview")["traces"][0]["id"])
    assert len(json.dumps(d, ensure_ascii=False).encode()) < 900_000 and "只显示开头" in str(d["spans"])       # 本机协议一行最多 1 MB
    assert memory.store.db.total_changes == before


def test_page_is_wired_and_text_only():
    js = (DESKTOP / "js" / "trace.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js and "markdown" not in js
    html = (DESKTOP / "index.html").read_text(encoding="utf-8")
    assert all(f'id="{i}"' in html for i in ("page-trace", "trace-list", "trace-detail", "trace-tools", "trace-refresh"))
    assert "trace: loadTrace" in (DESKTOP / "js" / "app.js").read_text(encoding="utf-8")
