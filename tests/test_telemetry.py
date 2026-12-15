"""结构化日志、执行 Trace 与长跑保护测试（全部离线，使用临时目录与假模型）。"""
import asyncio
import io
import json
import logging
import tempfile
from datetime import datetime
from pathlib import Path

from helpers import call, make_gateway, say
from myagent.personal.clock import FakeClock
from myagent.personal.scheduler import Job, Scheduler
from myagent.personal.telemetry import (
    TRACE_ID,
    Tracer,
    setup_structured_logging,
    silence_lark_console_logger,
)
from myagent.tools import Tool, ToolError, params


def _cleanup_myagent_handlers():
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_myagent_handler", False):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass


def test_structured_logging_writes_jsonl_silences_httpx_and_lark_stdout():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home = Path(tmp)
        console_buf = io.StringIO()
        console_handler = logging.StreamHandler(console_buf)
        root = logging.getLogger()
        root.addHandler(console_handler)

        lark_logger = logging.getLogger("Lark")
        lark_stdout_buf = io.StringIO()
        lark_direct = logging.StreamHandler(lark_stdout_buf)
        lark_logger.addHandler(lark_direct)

        try:
            log_path = setup_structured_logging(home)
            silence_lark_console_logger()
            assert all(type(h) is not logging.StreamHandler for h in lark_logger.handlers)

            tracer = Tracer(home / "logs" / "traces.jsonl", FakeClock(datetime(2026, 12, 5, 23, 0)))
            with tracer.span("run", "test", trace_id="tr-test123"):
                logging.getLogger("httpx").info("HTTP Request: POST https://api.deepseek.com 200 OK")
                logging.getLogger("Lark").error("receive message loop exit, err: closed")
                logging.getLogger("myagent.gateway").warning("主动消息未发送：测试告警")

            events_path = home / "logs" / "events.jsonl"
            assert log_path.is_file() and events_path.is_file()
            records = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line]
            assert not any(r["logger"] == "httpx" for r in records)
            lark_recs = [r for r in records if r["logger"] == "Lark"]
            assert len(lark_recs) == 1 and lark_recs[0]["trace_id"] == "tr-test123"
            assert lark_stdout_buf.getvalue() == ""
            assert "receive message loop exit" not in console_buf.getvalue()
            assert "测试告警" in console_buf.getvalue()
            assert TRACE_ID.get() is None
        finally:
            root.removeHandler(console_handler)
            if lark_direct in lark_logger.handlers:
                lark_logger.removeHandler(lark_direct)
            _cleanup_myagent_handlers()


def test_tracer_records_run_tool_spans_errors_and_formats_reports():
    script = [
        {"content": None, "tool_calls": [call("1", "ping"), call("2", "boom")]},
        {"content": "完成测试"},
    ]

    async def scenario(tmp):
        gw, _, memory, _, channels = make_gateway(tmp, script)
        gw.tools["ping"] = Tool("ping", "ping", params([]), lambda: "pong", read_only=True)
        def _boom():
            raise ToolError("boom err")
        gw.tools["boom"] = Tool("boom", "boom", params([]), _boom, read_only=True)
        gw.main = None

        await say(gw, "跑一下 ping 和 boom")
        assert channels["fake"].replies[-1] == "完成测试"

        spans = gw.tracer.read_spans()
        kinds = {(s["kind"], s["name"], s["status"]) for s in spans}
        assert ("run", "main", "ok") in kinds
        assert ("tool", "ping", "ok") in kinds
        assert ("tool", "boom", "error") in kinds
        assert ("memory", "facts", "ok") in kinds

        summary = await gw.command("/trace")
        assert "最近执行 Trace" in summary and "[run] main" in summary
        errs = await gw.command("/trace errors")
        assert "tool:boom" in errs and "boom err" in errs
        run_tid = [s["trace_id"] for s in spans if s["kind"] == "run"][0]
        detail = await gw.command(f"/trace {run_tid}")
        assert f"Trace {run_tid}" in detail and "[tool] ping" in detail and "[tool] boom" in detail

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_gateway_spawn_captures_background_exceptions_into_trace():
    async def scenario(tmp):
        gw, *_ = make_gateway(tmp, [])

        async def fail_bg():
            raise RuntimeError("bg boom")

        task = gw._spawn(fail_bg(), name="unit-fail")
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

        errs = gw.tracer.recent_errors()
        assert any(e["name"] == "error:bg:unit-fail" and "RuntimeError: bg boom" in e["msg"] for e in errs)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_scheduler_run_forever_survives_tick_exception():
    async def scenario(tmp):
        clock = FakeClock(datetime(2026, 12, 5, 10, 0))
        s = Scheduler(Path(tmp) / "cron.json", clock, lambda j: None)
        calls = {"n": 0}

        async def flaky_tick():
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("transient lock error")
            return []

        s.tick = flaky_tick
        runner = asyncio.create_task(s.run_forever(interval=1))
        for _ in range(5):
            await asyncio.sleep(0)
            if calls["n"] >= 2:
                break
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        assert calls["n"] >= 2

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_heartbeat_session_rotates_when_oversized():
    async def scenario(tmp):
        gw, llm, *_ = make_gateway(tmp, ["NO_REPLY"])
        hb = gw.scheduler.jobs["heartbeat"]
        hb_path = gw.cfg.home / "cron" / "heartbeat.jsonl"
        hb_path.parent.mkdir(parents=True, exist_ok=True)
        hb_path.write_text("x" * (130 * 1024) + "\n", encoding="utf-8")

        await gw._run_job(hb)
        old_path = gw.cfg.home / "cron" / "heartbeat.jsonl.old"
        assert old_path.is_file() and old_path.stat().st_size >= 130 * 1024
        assert hb_path.is_file() and hb_path.stat().st_size < 10 * 1024

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))
