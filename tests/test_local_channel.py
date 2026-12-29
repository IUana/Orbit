"""D55：本机渠道与 pa 客户端协议。网关真的跑 run_forever，客户端走真实 TCP（127.0.0.1），模型用 FakeLLM。"""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from helpers import call, make_gateway
from myagent.personal import cards
from myagent.tools import ToolError
from myagent.pa.client import GatewayOffline, GatewayRejected, connect, load_state, request, run_once
from myagent.pa.daemon import acquire_lock
from myagent.personal.channels import FakeChannel
from myagent.personal.channels.local import LocalServer, state_path

EARLY = datetime(2026, 12, 7, 6, 0)   # 早于 07:30：启动时不会补发早报


async def boot(tmp_path, script=(), *, feishu=False, **kw):
    home = tmp_path / "home"
    channels = {"local": LocalServer(home)}
    if feishu:
        channels = {"feishu": FakeChannel("feishu", remote=True), **channels}
    gw, llm, memory, clock, chans = make_gateway(tmp_path, list(script), channels=channels, start=EARLY, **kw)
    # FakeClock.sleep 会把假时间往前拨：调度循环空转几圈就跳过 08:00 跑起心跳。这里只测协议，不跑调度
    gw.scheduler.run_forever = lambda interval=30: asyncio.sleep(3600)
    task = asyncio.create_task(gw.run_forever())
    for _ in range(100):
        if state_path(home).is_file():
            break
        await asyncio.sleep(0.01)
    return gw, llm, home, task


async def shutdown(gw, task):
    gw.shutdown()
    await asyncio.wait_for(task, 5)


async def next_of(client, type_, timeout=5):
    while True:
        msg = await asyncio.wait_for(client.recv(), timeout)
        if msg is None or msg.get("type") == type_:
            return msg


def test_handshake_token_and_shutdown(tmp_path):
    async def main():
        gw, llm, home, task = await boot(tmp_path)
        state = load_state(home)
        good = dict(state)
        state_path(home).write_text(json.dumps({**state, "token": "wrong"}), encoding="utf-8")
        with pytest.raises(GatewayRejected, match="token"):
            await connect(home)
        state_path(home).write_text(json.dumps(good), encoding="utf-8")
        c = await connect(home, client="tui")
        cmds = {x["cmd"] for x in c.welcome["commands"]}
        assert {"/trip", "/记账", "/memory"} <= cmds
        assert "space" not in c.welcome["status"] and c.welcome["status"]["remote"] is None
        await c.close()
        # 任何渠道发 /exit 都不能关掉常驻网关
        reply, _ = await run_once(home, "/exit")
        assert "可用命令" in reply and not task.done()
        assert (await request(home, {"type": "shutdown"}, until="bye"))["type"] == "bye"
        await asyncio.wait_for(task, 5)
        assert not state_path(home).exists()
        with pytest.raises(GatewayOffline):
            await connect(home)
    asyncio.run(main())


def test_chat_turn_streams_and_status(tmp_path):
    async def main():
        gw, llm, home, task = await boot(tmp_path, ["你好呀，今天想学什么？"])
        reply, events = await run_once(home, "你好")
        assert reply == "你好呀，今天想学什么？"
        assert any(e["type"] == "delta" for e in events)
        st = await request(home, {"type": "status"}, until="status")
        assert st["next_job"]["name"] == "morning-brief"
        await shutdown(gw, task)
    asyncio.run(main())


def test_approval_bound_to_requesting_connection(tmp_path):
    async def main():
        script = [{"tool_calls": [call("c1", "memory_search", query="评测")]}, "好的"]
        gw, llm, home, task = await boot(tmp_path, script)
        (gw.cfg.home / "autonomy.toml").write_text('[tools]\nmemory_search = "confirm"\n', encoding="utf-8")
        await run_once(home, "/autonomy reload")
        a = await connect(home, client="tui")
        await a.send({"type": "input", "text": "查一下评测"})
        req = await next_of(a, "approval_request")
        b = await connect(home, client="tui")
        await b.send({"type": "approval", "id": req["id"], "choice": "once"})   # 别的连接答不了
        await b.send({"type": "stop"})                                         # 也停不了别人的 run
        await asyncio.sleep(0.1)
        assert not gw.main_task.done()
        await a.send({"type": "approval", "id": req["id"], "choice": "deny"})
        assert (await next_of(a, "reply"))["text"] == "好的"
        assert "拒绝" in llm.seen[1][-1]["content"]
        await a.close()
        await b.close()
        await shutdown(gw, task)
    asyncio.run(main())


def test_disconnect_during_approval_does_not_run_it(tmp_path):
    async def main():
        script = [{"tool_calls": [call("c1", "memory_search", query="评测")]}, "收到"]
        gw, llm, home, task = await boot(tmp_path, script)
        (gw.cfg.home / "autonomy.toml").write_text('[tools]\nmemory_search = "confirm"\n', encoding="utf-8")
        await run_once(home, "/autonomy reload")
        a = await connect(home, client="tui")
        await a.send({"type": "input", "text": "查一下评测"})
        await next_of(a, "approval_request")
        await a.close()
        await asyncio.wait_for(gw.main_task, 5)
        assert "还没有执行，在等用户批准" in llm.seen[1][-1]["content"]        # 不当成拒绝：重新打开还能点（D97，tests/test_durable.py）
        await shutdown(gw, task)
    asyncio.run(main())


def test_coder_running_blocks_new_connections_and_routes_approvals_to_feishu(tmp_path):
    async def main():
        gw, llm, home, task = await boot(tmp_path, feishu=True)
        gw.active = [SimpleNamespace(name="main"), SimpleNamespace(name="coder")]
        with pytest.raises(GatewayRejected, match="coding sub-agent"):
            await connect(home)
        gw.origin = "local:1"
        assert gw.approval_channel() is gw.channels["feishu"]
        gw.active = []
        await shutdown(gw, task)
    asyncio.run(main())


def test_proactive_mirrored_to_tui_and_not_counted_without_clients(tmp_path):
    async def main():
        gw, llm, home, task = await boot(tmp_path, feishu=True)
        gw.clock.set(datetime(2026, 12, 7, 10, 0))
        tui = await connect(home, client="tui")
        assert await gw.delivery.proactive("报告 1 月 10 日截止", "deadline", urgent_deadline=True)
        assert gw.channels["feishu"].sent == ["报告 1 月 10 日截止"]
        msg = await next_of(tui, "proactive")
        assert msg["mirror"] is True and msg["via"] == "feishu" and msg["source"] == "deadline"
        await tui.close()
        await shutdown(gw, task)

        # 没配飞书、也没有 pa 在线：不能把消息记成“已发”
        (tmp_path / "solo").mkdir()
        gw2, _, home2, task2 = await boot(tmp_path / "solo")
        gw2.clock.set(datetime(2026, 12, 7, 10, 0))
        # 只有本机渠道时也要带来源，桌面端才写得出“独立判断”而不是“提醒”
        solo = await connect(home2, client="tui")
        assert (await gw2.delivery.user("判断好了", "judgment"))[0]
        assert (await next_of(solo, "proactive"))["source"] == "judgment"
        await solo.close()
        await asyncio.sleep(0.05)
        assert await gw2.delivery.proactive("没人收", "deadline", urgent_deadline=True) is False
        assert gw2.memory.store.kv_get("proactive:2026-12-07", 0) == 0
        await shutdown(gw2, task2)
    asyncio.run(main())


def test_chat_input_refused_while_feishu_run_busy(tmp_path):
    async def main():
        gw, llm, home, task = await boot(tmp_path, feishu=True)
        gw.main_task = asyncio.get_running_loop().create_future()   # 假装飞书上有 run 在跑
        gw.origin = "feishu"
        with pytest.raises(GatewayRejected, match="飞书上有任务"):
            await run_once(home, "帮我看看今天的计划")
        reply, _ = await run_once(home, "/remind")                    # 斜杠命令不受影响
        assert reply and "可用命令" not in reply
        gw.main_task.cancel()
        gw.main_task = None
        await shutdown(gw, task)
    asyncio.run(main())


def test_single_instance_lock(tmp_path):
    first = acquire_lock(tmp_path)
    assert first is not None and acquire_lock(tmp_path) is None
    first.close()
    again = acquire_lock(tmp_path)
    assert again is not None
    again.close()


def test_state_file_survives_a_reader_holding_it(tmp_path):
    """orbit stop 正在读状态文件时网关去删它，Windows 会拒绝：重试，不能留下文件让 orbit stop 白等 20 秒。"""
    from myagent.personal.channels.local import _persist
    tries = []

    def unlink():
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError("另一个程序正在使用此文件")
        return "ok"
    assert asyncio.run(_persist(unlink)) == "ok" and len(tries) == 3


def test_startup_catch_up_does_not_block_inbox(tmp_path):
    """2026-12-08：开机补发早报要好几分钟，以前同步 await，pa 连上后发什么都卡住。"""
    async def main():
        home = tmp_path / "home"
        gw, llm, memory, clock, chans = make_gateway(tmp_path, [], channels={"local": LocalServer(home)}, start=EARLY)
        gw.scheduler.run_forever = lambda interval=30: asyncio.sleep(3600)
        started = asyncio.Event()

        async def slow_catch_up():
            started.set()
            await asyncio.sleep(30)
            return []
        gw.jobs.catch_up = slow_catch_up
        task = asyncio.create_task(gw.run_forever())
        await asyncio.wait_for(started.wait(), 5)
        reply, _ = await asyncio.wait_for(run_once(home, "/记账 21.5 午饭"), 5)
        assert "已记账" in reply and "21.50" in reply
        await shutdown(gw, task)
    asyncio.run(main())


def test_queued_command_from_closed_connection_runs_and_gateway_survives(tmp_path):
    """2026-12-08 真实事故：pa 断开后，排队的 /记账 处理时 channels['local:3'] 抛 KeyError，网关整个退出。"""
    async def main():
        gw, llm, home, task = await boot(tmp_path)
        gate = asyncio.Event()
        real_command = gw.command

        async def slow_command(text, *, channel=None):
            await gate.wait()                  # 模拟网关正忙：命令排着队
            return await real_command(text, channel=channel)
        gw.command = slow_command
        c = await connect(home, client="tui")
        await c.send({"type": "input", "text": "/记账 21.5 午饭"})
        await asyncio.sleep(0.1)
        await c.close()
        await asyncio.sleep(0.1)
        gw.channels.pop(c.welcome["name"], None)   # 最坏情况：渠道已经被摘掉
        gate.set()
        await asyncio.sleep(0.2)
        assert not task.done()                                    # 网关还活着
        row = gw.memory.store.db.execute("SELECT amount, note FROM ledger").fetchone()
        assert (row["amount"], row["note"]) == (21.5, "午饭")     # 命令照常执行了
        gw.command = real_command
        reply, _ = await run_once(home, "/remind")
        assert reply and "可用命令" not in reply
        await shutdown(gw, task)
    asyncio.run(main())


def test_card_buttons_round_trip_without_exposing_values(tmp_path):
    """D64：确认卡片带按钮发给 TUI；客户端只回传卡片编号和按钮序号，值留在网关，一张卡片只能点一次。"""
    from myagent.extensions.review.playbooks import build_playbook_preview

    async def main():
        vault = tmp_path / "vault"
        vault.mkdir()
        gw, llm, home, task = await boot(tmp_path, vault=vault)
        c = await connect(home, client="tui")
        conn = gw.channels[c.welcome["name"]]
        store = gw.memory.store
        keep = build_playbook_preview(store, gw.clock, "GPU 排错", {"trigger": ["容器里 CUDA 不可用"], "steps": ["加 --gpus all"]})
        drop = build_playbook_preview(store, gw.clock, "另一个", {"trigger": ["a b"], "steps": ["c d"]})
        await conn.send_card(keep["card"], text_fallback="fallback")
        card = await next_of(c, "card")
        assert card["title"] == "Playbook 复盘预览：GPU 排错" and card["buttons"] == ["确认写入 Playbook", "丢弃"] and card["primary"] == 0
        assert "加 --gpus all" in card["text"] and keep["preview_id"] not in json.dumps(card["buttons"])
        assert "value" not in json.dumps(card)
        await c.send({"type": "card_action", "card": card["id"], "index": 0})
        res = await next_of(c, "card_result")
        assert res["card"] == card["id"] and "已写入 Vault" in res["text"] and "Playbooks/GPU 排错.md" in res["text"]
        assert (vault / "Playbooks" / "GPU 排错.md").is_file()
        await c.send({"type": "card_action", "card": card["id"], "index": 1})        # 同一张卡片再点：不执行
        assert "已经处理过" in (await next_of(c, "card_result"))["text"]
        await conn.send_card(drop["card"])
        card2 = await next_of(c, "card")
        await c.send({"type": "card_action", "card": card2["id"], "index": 7})       # 越界的序号
        assert "已经处理过" in (await next_of(c, "card_result"))["text"]
        assert store.kv_get(f"vault_preview:{drop['preview_id']}")["status"] == "pending"

        # 要做一会儿的（async 的处理函数，D98）：做完才说结果，期间这条连接照样能用；窗口先关了，事情也照样做完
        go, did = asyncio.Event(), []

        async def slow(value):
            await go.wait()
            did.append(value["n"])
            if value["n"] == 2:
                raise ToolError("写不进去")
            return {"text": f"第 {value['n']} 件做完了"}
        gw.ext.loaded["learning"].card("slow_thing", slow)
        for n in (1, 2, 3):
            await conn.send_card(cards.card("慢的", "x", cards.button("做", kind="slow_thing", n=n)))
        ids = [(await next_of(c, "card"))["id"] for _ in range(3)]
        for i in ids:
            await c.send({"type": "card_action", "card": i, "index": 0})
        await c.send({"type": "ping"})
        await next_of(c, "pong")
        assert did == []
        go.set()
        got = {(m := await next_of(c, "card_result"))["card"]: m["text"] for _ in range(3)}
        assert got == {ids[0]: "第 1 件做完了", ids[1]: "处理失败：写不进去", ids[2]: "第 3 件做完了"}
        go.clear()
        await conn.send_card(cards.card("慢的", "x", cards.button("做", kind="slow_thing", n=4)))
        await c.send({"type": "card_action", "card": (await next_of(c, "card"))["id"], "index": 0})
        await c.send({"type": "ping"})
        await next_of(c, "pong")
        await c.close()
        await asyncio.sleep(0.05)
        go.set()
        await asyncio.sleep(0.05)
        assert did[-1] == 4
        await shutdown(gw, task)
    asyncio.run(main())
