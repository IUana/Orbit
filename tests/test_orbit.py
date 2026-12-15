"""D72 改名 Orbit：首次见面开场白、命令名、旧自启任务名的兼容。全部离线。"""
import asyncio
import tomllib
from pathlib import Path

from helpers import make_gateway
from myagent.pa import daemon
from myagent.personal import onboarding as ob
from myagent.personal.gateway import STOP
from myagent.session import Session

ROOT = Path(__file__).resolve().parents[1]


def _messages(session):
    return [e["message"] for e in session.events if e["type"] == "message"]


def test_greeting_written_once_after_wizard(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [])
    store = memory.store
    session = Session(tmp_path / "s.jsonl")
    assert not ob.greet_once(store, clock, session)              # 向导没走完：不打招呼
    ob.finish(store, clock)
    assert ob.greet_once(store, clock, session)
    assert _messages(session) == [{"role": "assistant", "content": ob.GREETING}]
    assert not ob.greet_once(store, clock, session)              # 只说一次
    assert len(_messages(session)) == 1
    assert ob.GREETING.startswith("你好，我是 Orbit。") and ob.GREETING.endswith("今天，想先从哪一件事开始？")


def test_no_greeting_when_main_session_already_has_chat(tmp_path):
    """老用户升级（或者向导之前就聊过）：已经认识了，不再自我介绍，但也记下“见过”，以后不会突然冒出来。"""
    gw, _, memory, clock, _ = make_gateway(tmp_path, [])
    session = Session(tmp_path / "s.jsonl")
    session.add_message({"role": "user", "content": "你好"}, raw="你好")
    ob.finish(memory.store, clock)
    assert not ob.greet_once(memory.store, clock, session)
    assert len(_messages(session)) == 1
    session2 = Session(tmp_path / "s2.jsonl")
    assert not ob.greet_once(memory.store, clock, session2)


def _run_once(gw):
    gw._startup_catch_up = lambda: asyncio.sleep(0)
    gw.scheduler.run_forever = lambda: asyncio.Event().wait()

    async def scenario():
        task = asyncio.create_task(gw.run_forever())
        gw.inbox.put_nowait(STOP)
        await asyncio.wait_for(task, 2)
    asyncio.run(scenario())


def test_gateway_greets_in_main_session_on_first_start(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [])
    ob.finish(memory.store, clock)
    _run_once(gw)
    assert _messages(gw.main_agent().session) == [{"role": "assistant", "content": ob.GREETING}]
    _run_once(gw)                                                  # 再启动一次不重复
    assert len(_messages(gw.main_agent().session)) == 1


def test_setup_mode_does_not_greet(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [])
    ob.finish(memory.store, clock)
    gw.setup_missing = ["LLM_API_KEY"]
    _run_once(gw)
    assert _messages(gw.main_agent().session) == []
    assert not memory.store.kv_get("onboarding_greeted")           # 配好模型、重启之后还会打招呼


def test_cli_command_is_orbit():
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts == {"orbit": "myagent.pa:main"}


def test_autostart_also_removes_legacy_task(monkeypatch):
    """D72 之前注册的计划任务叫“MyAgent Personal Gateway”：撤销时要一起删，重新注册前也要先删，免得登录时起两个网关。"""
    existing = {"MyAgent Personal Gateway"}
    calls = []

    class R:
        def __init__(self, code):
            self.returncode, self.stdout, self.stderr = code, "", ""

    def fake(*args):
        calls.append(args)
        op, name = args[0], args[2]
        if op == "/Query":
            return R(0 if name in existing else 1)
        if op == "/Delete":
            ok = name in existing
            existing.discard(name)
            return R(0 if ok else 1)
        existing.add(name)
        return R(0)

    monkeypatch.setattr(daemon, "_schtasks", fake)
    monkeypatch.setattr(daemon.os, "name", "nt")
    assert daemon.autostart_state().startswith("已注册")
    assert daemon.autostart(False) == "已取消登录自启。" and not existing
    assert daemon.autostart(False) == "本来就没有注册登录自启。"

    existing.add("MyAgent Personal Gateway")
    assert "Orbit Gateway" in daemon.autostart(True)
    assert existing == {"Orbit Gateway"}
