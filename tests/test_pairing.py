"""D70 ④：飞书配对码。只有看得到桌面端的人知道码；过期、错满次数、用过一次都作废；绑定立即生效。"""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

from dotenv import dotenv_values

from helpers import make_gateway
from myagent.personal import onboarding as ob
from myagent.personal.channels import FakeChannel
from myagent.personal.channels.feishu import FeishuChannel
from myagent.personal.clock import FakeClock
from myagent.personal.pairing import MAX_TRIES, TTL_SECONDS, Pairing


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


def test_gateway_binds_owner_on_correct_code(tmp_path):
    feishu = FakeChannel("feishu")
    feishu.owner = None
    gw, *_ = make_gateway(tmp_path, [], channels={"fake": FakeChannel("fake"), "feishu": feishu})
    gw.settings.environ, gw.settings.external = {}, set()
    res = asyncio.run(gw.wizard_request({"type": "wizard_feishu_pair", "req": 1}))
    assert res["running"] and len(res["code"]) == 6

    async def scenario():
        gw.on_pair_attempt("feishu", "ou_stranger", "000000" if res["code"] != "000000" else "111111")
        gw.on_pair_attempt("feishu", "ou_me", res["code"])
        await asyncio.sleep(0)
    asyncio.run(scenario())
    assert feishu.owner == "ou_me" and dotenv_values(gw.cfg.home / ".env")["FEISHU_OWNER_OPEN_ID"] == "ou_me"
    status = asyncio.run(gw.wizard_request({"type": "wizard_feishu_status"}))
    assert status["bound"] and not status["pairing"]


def test_pair_requires_running_feishu_channel(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    res = asyncio.run(gw.wizard_request({"type": "wizard_feishu_pair"}))
    assert not res["running"] and "code" not in res and "重启" in res["hint"]


def test_feishu_channel_routes_codes_only_during_pairing():
    calls, submitted = [], []
    gateway = SimpleNamespace(pairing=Pairing(FakeClock(datetime(2026, 12, 13, 10, 0))),
                              on_pair_attempt=lambda *a: calls.append(a), submit=submitted.append)
    ch = FeishuChannel("app", "secret", None)
    ch.gateway = gateway
    ch.loop = SimpleNamespace(call_soon_threadsafe=lambda fn, *a: fn(*a))

    def message(mid, text, sender="ou_x"):
        return SimpleNamespace(event=SimpleNamespace(
            message=SimpleNamespace(message_id=mid, chat_type="p2p", message_type="text",
                                    content=json.dumps({"text": text})),
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=sender))))
    ch._on_message(message("m1", "123456"))                 # 没开配对：未绑定用户的消息直接忽略
    assert calls == [] and submitted == []
    code = gateway.pairing.start()["code"]
    ch._on_message(message("m2", code))
    assert calls == [("feishu", "ou_x", code)] and submitted == []


def test_test_feishu_credentials_with_fake_post():
    ok = asyncio.run(ob.test_feishu("cli_a", "s", post=lambda url, body: {"code": 0, "tenant_access_token": "t"}))
    bad = asyncio.run(ob.test_feishu("cli_a", "s", post=lambda url, body: {"code": 10014, "msg": "app secret invalid"}))
    assert ok == {"ok": True} and not bad["ok"] and "10014" in bad["error"] and "t" not in str(ok)
