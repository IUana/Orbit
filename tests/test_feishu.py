"""飞书扩展（D70 ④、D83）：配对码；连上、换设置、关掉都当场生效，不用重启网关。

端到端那条测试在本机起一个假的飞书服务器（HTTP + WebSocket），用真的 lark-oapi 连它，不联网。"""
import asyncio
import json
import threading
from datetime import datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from helpers import make_gateway
from myagent.extensions import feishu
from myagent.extensions.feishu.channel import FeishuChannel
from myagent.extensions.feishu.pairing import MAX_TRIES, TTL_SECONDS, Pairing
from myagent.personal.channels import FakeChannel
from myagent.personal.clock import FakeClock

KEYS = {"FEISHU_APP_ID": "cli_1", "FEISHU_APP_SECRET": "s1"}


def gateway(tmp_path, script=(), *, make=None, keys=KEYS):
    """本机渠道 + 飞书扩展。make 代替真的渠道类。"""
    gw, *_ = make_gateway(tmp_path, list(script), channels={"local": FakeChannel("local")})
    gw.settings.environ, gw.settings.external = {}, set()
    gw.ext.opts["feishu"] = {"channel": make} if make else {}
    asyncio.run(gw.request({"type": "settings_set", "changes": keys}))
    return gw


def fake_channel(app_id, secret, owner, *, pairing, on_pair):
    ch = FakeChannel("feishu")
    ch.app_id, ch.owner, ch.pairing, ch.on_pair = app_id, owner, pairing, on_pair
    return ch


def test_pairing_code_lifecycle():
    clock = FakeClock(datetime(2026, 12, 13, 10, 0))
    p = Pairing(clock)
    assert not p.active() and not p.check("123456")
    code = p.start()["code"]
    assert len(code) == 6 and code.isdigit() and p.looks_like_code(code) and not p.looks_like_code("你好")
    assert p.check(code) and not p.active() and not p.check(code)              # 用一次就失效
    code = p.start()["code"]
    for _ in range(MAX_TRIES):
        assert not p.check("000000" if code != "000000" else "111111")
    assert not p.active() and not p.check(code)                               # 错满次数作废
    code = p.start()["code"]
    clock.advance(seconds=TTL_SECONDS + 1)
    assert not p.active() and not p.check(code)                               # 过期
    p.start()
    assert not p.check("１２３４５６") and not p.check("12345a")                  # 全角数字、非数字不抛异常


def test_binds_owner_on_correct_code(tmp_path):
    gw = gateway(tmp_path, make=fake_channel)
    ch = gw.ext.channels()[0]
    res = asyncio.run(gw.request({"type": "feishu_pair", "req": 1}))
    assert res["running"] and len(res["code"]) == 6 and ch.owner is None

    async def scenario():
        ch.on_pair("ou_stranger", "000000" if res["code"] != "000000" else "111111")
        assert ch.owner is None and ch.sent == []                              # 错了不回应：可能是陌生人
        ch.on_pair("ou_me", res["code"])
        await asyncio.sleep(0)
    asyncio.run(scenario())
    assert ch.owner == "ou_me" and "绑定成功" in ch.sent[0] and dotenv_values(gw.cfg.home / ".env")["FEISHU_OWNER_OPEN_ID"] == "ou_me"
    status = asyncio.run(gw.request({"type": "feishu_status"}))
    assert status["bound"] and not status["pairing"]
    asyncio.run(gw.request({"type": "settings_set", "changes": {"FEISHU_APP_ID": "cli_2"}}))
    assert [(c.app_id, c.owner) for c in gw.ext.channels()] == [("cli_2", "ou_me")]          # 换了应用设置，绑定的人还在


def test_nothing_connects_without_credentials_or_outside_the_real_gateway(tmp_path):
    for sub, make, keys in (("a", fake_channel, {"FEISHU_APP_ID": "cli_1"}), ("b", None, KEYS)):      # 没填全；不是真的网关（评测会带上真的 .env）
        (tmp_path / sub).mkdir()
        gw = gateway(tmp_path / sub, make=make, keys=keys)
        assert "feishu" in gw.ext.loaded and gw.ext.channels() == []
        res = asyncio.run(gw.request({"type": "feishu_pair"}))
        assert not res["running"] and "code" not in res and "App ID" in res["hint"]


def test_channel_routes_codes_only_during_pairing():
    calls, submitted = [], []
    pairing = Pairing(FakeClock(datetime(2026, 12, 13, 10, 0)))
    ch = FeishuChannel("app", "secret", None, pairing=pairing, on_pair=lambda *a: calls.append(a))
    ch.gateway = SimpleNamespace(submit=submitted.append)
    ch.loop = SimpleNamespace(call_soon_threadsafe=lambda fn, *a: fn(*a))

    def message(mid, text, sender="ou_x"):
        return SimpleNamespace(event=SimpleNamespace(
            message=SimpleNamespace(message_id=mid, chat_type="p2p", message_type="text",
                                    content=json.dumps({"text": text})),
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=sender))))
    ch._on_message(message("m1", "123456"))                 # 没开配对：未绑定用户的消息直接忽略
    assert calls == [] and submitted == []
    code = pairing.start()["code"]
    ch._on_message(message("m2", code))
    assert calls == [("ou_x", code)] and submitted == []


def test_credentials_check_with_fake_post():
    ok = asyncio.run(feishu.check("cli_a", "s", post=lambda url, body: {"code": 0, "tenant_access_token": "t"}))
    bad = asyncio.run(feishu.check("cli_a", "s", post=lambda url, body: {"code": 10014, "msg": "app secret invalid"}))
    assert ok == {"ok": True} and not bad["ok"] and "10014" in bad["error"] and "t" not in str(ok)
    with pytest.raises(ValueError, match="App Secret"):
        asyncio.run(feishu.check("cli_a", " "))


def test_a_channel_that_fails_to_start_does_not_stop_the_gateway(tmp_path):
    class Broken(FakeChannel):
        async def start(self, gateway):
            raise RuntimeError("SDK 没装")

    async def main():
        task = asyncio.create_task(gw.run_forever())
        await asyncio.sleep(0.05)
        assert "feishu" not in gw.channels and gw.status_snapshot()["remote"] is None
        assert (await gw.command("/help")).startswith("可用命令")
        gw.shutdown()
        await asyncio.wait_for(task, 5)
    gw = gateway(tmp_path, make=lambda *a, **kw: Broken("feishu"))
    gw.scheduler.run_forever = lambda interval=30: asyncio.sleep(3600)
    asyncio.run(main())


class FakeFeishu:
    """假的飞书服务器：发 token、发长连接地址、收机器人发出的消息；push() 模拟用户在飞书里说话。"""

    def __init__(self):
        self.apps, self.sent, self.conns = [], [], []

    async def __aenter__(self):
        import websockets
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                out = {"code": 0, "msg": "ok"}
                if "tenant_access_token" in self.path:
                    out |= {"tenant_access_token": "t", "expire": 7200}
                elif "endpoint" in self.path:
                    outer.apps.append(body["AppID"])
                    out["data"] = {"URL": f"ws://127.0.0.1:{outer.port}/?device_id=d&service_id=1"}
                else:
                    outer.sent.append(json.loads(body["content"]))
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        async def serve(ws, *_):
            self.conns.append(ws)
            try:
                async for _ in ws:
                    pass
            finally:
                self.conns.remove(ws)
        self.ws = await websockets.serve(serve, "127.0.0.1", 0)
        self.port = next(iter(self.ws.sockets)).getsockname()[1]
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        return self

    async def __aexit__(self, *exc):
        self.http.shutdown()
        self.http.server_close()
        self.ws.close()

    async def push(self, mid, text, sender="ou_me"):
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame
        f = Frame(SeqID=1, LogID=1, service=1, method=1)
        for k, v in {"type": "event", "message_id": mid, "trace_id": mid, "sum": "1", "seq": "0"}.items():
            h = f.headers.add()
            h.key, h.value = k, v
        f.payload = json.dumps({"schema": "2.0", "header": {"event_id": mid, "event_type": "im.message.receive_v1", "token": ""}, "event": {
            "sender": {"sender_id": {"open_id": sender}},
            "message": {"message_id": mid, "chat_type": "p2p", "message_type": "text", "content": json.dumps({"text": text})}}}).encode()
        await self.conns[-1].send(f.SerializeToString())

    def said(self) -> str:
        return json.dumps(self.sent, ensure_ascii=False)


async def until(check, what, timeout=15):
    for _ in range(int(timeout / 0.02)):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"等不到：{what}")


def test_connects_reconnects_and_disconnects_without_a_restart(tmp_path, monkeypatch):
    """真的 SDK 连假的服务器：填好密钥就连上 → 配对 → 对话 → 换应用时旧连接断开、只剩新的 → 在飞书里关掉扩展，回复还送得到。"""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    threads = lambda: [t for t in threading.enumerate() if t.name == "feishu-ws"]

    async def main():
        async with FakeFeishu() as server:
            gw.ext.opts["feishu"] = {"channel": partial(FeishuChannel, domain=server.url)}
            task = asyncio.create_task(gw.run_forever())
            await asyncio.sleep(0.05)
            await gw.request({"type": "settings_set", "changes": KEYS})
            await until(lambda: server.conns and "feishu" in gw.channels, "填好密钥就连上")
            assert gw.remote_channel() is None and gw.push_channel() is gw.channels["local"]        # 还没绑定：不能往那边发

            await server.push("m0", "你是谁", sender="ou_stranger")
            await server.push("m1", (await gw.request({"type": "feishu_pair"}))["code"])
            await until(lambda: "绑定成功" in server.said(), "配对")
            assert gw.status_snapshot()["remote"] == "feishu"
            await server.push("m2", "你好")
            await server.push("m2", "你好")                          # 飞书会重复投递
            await until(lambda: "在的" in server.said(), "回复")
            assert len(gw.main_agent().session.user_turns()) == 1

            old = threads()
            await gw.request({"type": "settings_set", "changes": {"FEISHU_APP_ID": "cli_2"}})
            await until(lambda: server.apps == ["cli_1", "cli_2"] and len(server.conns) == 1 and not old[0].is_alive(), "换应用")
            await until(lambda: gw.status_snapshot()["remote"] == "feishu", "新的连接接管")

            await server.push("m3", "/ext disable feishu")
            await until(lambda: "已关闭「飞书" in server.said(), "关掉之后的回复")
            await until(lambda: not server.conns and not threads(), "断开")
            assert "feishu" not in gw.channels
            gw.shutdown()
            await asyncio.wait_for(task, 5)
            ch = FeishuChannel("cli_1", "s", "ou_me", domain=server.url)
            assert await ch.reachable()                          # 对方回 404、501 都算连得上（D86）
        assert not await ch.reachable()
    gw = gateway(tmp_path, ["在的"], keys={})
    gw.cfg.morning_brief = gw.cfg.evening_checkin = "off"      # 启动时会补早报，里面的例行检查（D89）会用掉剧本里的那句回复
    gw.scheduler.run_forever = lambda interval=30: asyncio.sleep(3600)
    asyncio.run(main())
