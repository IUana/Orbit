"""D71 桌面端接口：对话历史、任务页、飞书对话转给本机客户端。全部离线。"""
import asyncio

from helpers import call, make_gateway, say
from myagent.personal import history as hist
from myagent.personal.channels import FakeChannel
from myagent.personal.tasks import create_task, get_task


class FakeLocal(FakeChannel):
    """只记 relay 的本机渠道替身。"""

    def __init__(self):
        super().__init__("local")
        self.relayed = []

    async def relay(self, role, text, via):
        self.relayed.append((role, text, via))


def test_history_items_show_what_the_user_saw(tmp_path):
    script = [{"tool_calls": [call("c1", "ledger_add", amount=35, note="午饭")]}, "记好了：35 元午饭", "不客气"]
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script)
    asyncio.run(say(gw, "午饭 35"))
    gw.pending_notes.append("[主动消息 · morning · 12-14 07:30] ## 早报\n- 一篇论文")
    gw._flush_notes()
    asyncio.run(say(gw, "谢谢"))
    items = gw.history_request({"type": "history", "req": 7})
    assert items["req"] == 7 and items["more"] is False and items["session"] is None
    roles = [(i["role"], i["text"][:5]) for i in items["items"]]
    assert roles == [("user", "午饭 35"), ("assistant", "记好了：3"), ("proactive", "## 早报"), ("user", "谢谢"),
                     ("assistant", "不客气")]
    assert items["items"][1]["tools"] == ["ledger_add"] and items["items"][2]["source"] == "morning"
    assert all("<recall" not in i["text"] for i in items["items"])        # 用户原话，不带召回块
    page = gw.history_request({"type": "history", "before": 3, "limit": 2})
    assert [i["text"] for i in page["items"]] == ["记好了：35 元午饭", "## 早报\n- 一篇论文"] and page["more"]


def test_history_rejects_paths_and_lists_archived_sessions(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, ["你好呀"])
    asyncio.run(say(gw, "第一条消息"))
    old = gw.main_agent().session.path.name
    clock.advance(seconds=5)

    async def rotate():
        gw.rotate()
        await gw.memory.drain()
    asyncio.run(rotate())
    for bad in ("../memory.db", "CURRENT", "main-x.jsonl"):
        assert gw.history_request({"type": "history", "session": bad})["type"] == "error"
    sessions = gw.history_request({"type": "history_sessions"})["sessions"]
    assert [s["name"] for s in sessions] == [old] and sessions[0]["title"] == "第一条消息"
    assert sessions[0]["end_ts"] >= sessions[0]["ts"] and sessions[0]["count"] == 1
    got = gw.history_request({"type": "history", "session": old})
    assert got["session"] == old and got["items"][0]["text"] == "第一条消息"
    assert hist.page([{"i": n} for n in range(120)])["start"] == 70


def test_feishu_turn_is_relayed_and_tagged(tmp_path):
    local, feishu = FakeLocal(), FakeChannel("feishu")
    gw, llm, *_ = make_gateway(tmp_path, ["在的"], channels={"feishu": feishu, "local": local})
    asyncio.run(say(gw, "在吗", channel="feishu"))
    assert local.relayed == [("user", "在吗", "feishu"), ("assistant", "在的", "feishu")]
    items = gw.history_request({"type": "history"})["items"]
    assert [(i["role"], i.get("via")) for i in items] == [("user", "feishu"), ("assistant", "feishu")]
    assert all("via" not in m for m in llm.seen[0])                     # 渠道标记不进模型上下文


def test_tasks_page_overview_and_buttons(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [])
    t = create_task(memory.store, clock, kind="trip", goal="去上海开会", space="life", status="active")
    asyncio.run(gw.actions.call("reminder_add", text="交作业", kind="once", at="2026-10-26T09:00"))
    create_task(memory.store, clock, kind="path", goal="学 RLHF", space="study", status="active", steps=[])
    ov = asyncio.run(gw.tasks_request({"type": "tasks_overview", "req": 1}))
    assert ov["req"] == 1 and [x["goal"] for x in ov["tasks"]] == ["去上海开会"]
    assert [r["text"] for r in ov["reminders"]] == ["交作业"] and not ov["reminders"][0]["repeat"]
    assert ov["paths"][0]["goal"] == "学 RLHF" and ov["paths"][0]["total"] == 0
    assert all(r["id"] not in ("morning-brief", "heartbeat") for r in ov["reminders"])   # 内置任务不出现在任务页
    done = asyncio.run(gw.tasks_request({"type": "tasks_update", "id": t["id"], "action": "done"}))
    assert done["type"] == "tasks_result" and get_task(memory.store, t["id"])["status"] == "done" and not done["tasks"]
    rid = ov["reminders"][0]["id"]
    out = asyncio.run(gw.tasks_request({"type": "tasks_cancel_reminder", "id": rid}))
    assert out["type"] == "tasks_result" and not out["reminders"] and rid not in gw.scheduler.jobs
    bad = asyncio.run(gw.tasks_request({"type": "tasks_update", "id": t["id"], "action": "delete"}))
    assert bad["type"] == "error"
    perm = asyncio.run(gw.tasks_request({"type": "permission_set", "mode": "只读"}))
    assert perm["mode"] == "readonly" and gw.status_snapshot()["permission_label"] == "只读"
    assert asyncio.run(gw.tasks_request({"type": "permission_set", "mode": "全部自动"}))["type"] == "error"
    sp = asyncio.run(gw.tasks_request({"type": "space_set", "space": "生活"}))
    assert sp["status"]["space"] == "life" and gw.current_space() == "life"


def test_command_catalog_hides_disabled_modules(tmp_path):
    gw, *_ = make_gateway(tmp_path, [], modules={"learning"})
    cmds = {c["cmd"] for c in gw.command_catalog()}
    assert "/测验" in cmds and "/记账" not in cmds and "/trip" not in cmds and "/remind" in cmds


def test_brief_only_sessions_are_listed_with_their_sources(tmp_path):
    """只有早报 / 晚间消息、用户没说过话的会话也要能在侧栏翻到（以前被跳过，那几天的早报就看不到了）。"""
    gw, llm, memory, clock, chans = make_gateway(tmp_path, ["好的"])
    gw.pending_notes += ["[主动消息 · morning · 12-03 07:30] ## 早报", "[主动消息 · evening · 12-03 21:30] 今天怎么样？",
                         "[主动消息 · morning · 12-04 07:30] ## 早报"]
    gw._flush_notes()
    brief_only = gw.main_agent().session.path.name
    clock.advance(seconds=5)

    async def rotate():
        gw.rotate()
        await gw.memory.drain()
    asyncio.run(rotate())
    clock.advance(seconds=5)
    asyncio.run(say(gw, "你好"))
    s = gw.history_request({"type": "history_sessions"})["sessions"]
    assert [x["name"] for x in s] == [brief_only]
    assert s[0]["title"] == "" and s[0]["sources"] == ["morning", "evening"] and s[0]["count"] == 0


def test_space_home_differs_by_space_and_is_read_only(tmp_path):
    """D78：顶栏摘要跟着空间换。学习说复习和目标，生活说提醒、行程和花销；没有内容就是空的。"""
    from myagent.personal.tasks import create_task
    gw, _, memory, clock, _ = make_gateway(tmp_path, [])
    ask = lambda: asyncio.run(gw.tasks_request({"type": "space_home", "req": 1}))
    assert ask() == {"type": "space_home", "space": "study", "space_label": "学习", "items": [], "req": 1}
    store = memory.store
    with store.db:
        store.db.execute("INSERT INTO spots(id, title, last_review, due) VALUES ('s1', 'Redis', ?, ?)", (clock.time() - 9, clock.time() - 1))
    asyncio.run(gw.command("/记账 35 午饭"))
    create_task(store, clock, kind="trip", goal="去上海开会", space="life", status="active", deadline=clock.time() + 86400)
    life = ask()
    assert life["space"] == "life" and [i["icon"] for i in life["items"]] == ["travel", "life"]
    assert "35 元" in life["items"][1]["text"]
    asyncio.run(gw.tasks_request({"type": "space_set", "space": "学习"}))
    before = store.db.total_changes
    study = ask()
    assert [i["text"] for i in study["items"]] == ["1 个知识点该复习了"] and store.db.total_changes == before
