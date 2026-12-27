"""D85 社交邀约第 2 步：回复草稿、对方答应后排行程、原来的安排逐件处理。人名、学校都是编的。"""
import asyncio
import json
import re
from datetime import date, datetime

import pytest

from helpers import call, say
from myagent.extensions.invites import reply, todo
from myagent.extensions.invites.book import Book
from myagent.extensions.travel import travel, trips
from myagent.llm import FakeLLM
from test_invites import BACK, FRI, GO, TRAINS, TZ, ask, book, boot, buttons, click

MEETING = ("机密周会", "20270101T140000", "20270101T160000")
GOES = "小林喊我下周五去杭州玩"


def visit(messages) -> str:
    """假差旅 agent：照着约好的时间排，车次用查到的。"""
    trip = json.loads(re.findall(r"<trip>\n(.*?)\n</trip>", "\n".join(str(m.get("content") or "") for m in messages), re.S)[-1])
    meet = trip["meet"]
    leg = lambda t: {k: t[k] for k in ("from", "to", "depart", "arrive")} | {"train": t["code"], "seat": "二等座", "price": 73}      # noqa: E731
    days = [{"date": d, "items": []} for d in trip["dates"]]
    days[0]["items"] = [{"start": meet["start"], "end": meet["end"] or "20:00", "title": "见朋友", "place": "杭州", "kind": "activity", "source": "约好的", "cost": 0}]
    n = len(days) - 1
    return json.dumps({"summary": "去杭州见朋友", "outbound": leg(GO), "return": leg(BACK) if not n else None, "hotel": {"name": None, "area": "市区", "price_per_night": None, "source": "建议"},
                       "days": days, "budget": {"transport": 146, "hotel": 600 * n, "food": 0, "tickets": 0, "other": 0}, "notes": [], "packing": []}, ensure_ascii=False)


def start(tmp_path, script=(), *, events=(MEETING,), planner=None, said=GOES, **kw):
    """说一句、出决定卡。"""
    planner = planner or FakeLLM(script=visit)
    gw, llm, memory, clock, chans = boot(tmp_path, [ask(who="小林", when="下周五", city="杭州", matter="玩"), "看卡片", *script], events=events, travel_llm=planner, **kw)
    asyncio.run(say(gw, said))
    return gw, llm, memory, clock, chans["fake"], planner


def last(ch) -> str:
    return json.dumps(ch.cards[-1], ensure_ascii=False)


def said_by_models(*llms) -> str:
    return "".join(json.dumps(x.seen, ensure_ascii=False) for x in llms)


def session(gw) -> str:
    return json.dumps(gw.main_agent().session.events, ensure_ascii=False)


# ---------------- 回复草稿（纯模板） ----------------
def inv(key, impacts=(), assumed=(), **picked):
    p = {"key": key, "day": "2027-01-01", "start": 600, "hours": 6, "nights": 0, **picked}
    return {"data": {"eff": {"day": "2027-01-01", "assumed": dict.fromkeys(assumed, "没说")}, "picked": p, "options": [{"key": "go", "impacts": list(impacts)}]}}


def test_replies_are_vague_unless_the_reason_is_wanted():
    clash = {"level": "hard", "kind": "event", "text": "撞上「周会」", "title": "周会"}
    assert reply.draft(inv("go", assumed=("start",))) == "好呀，1 月 1 日（周五） 见！我大概上午 10 点到，你方便吗？"
    assert reply.draft(inv("go", start=870, nights=1)) == "好呀，1 月 1 日（周五） 下午 2 点半见，住 1 晚！"
    assert reply.draft(inv("shift", [clash], start=540, hours=4)) == "1 月 1 日（周五） 可以，不过那天我还有点别的事。能不能上午 9 点见，待到下午 1 点左右？"
    assert reply.draft(inv("move", [clash], day="2027-01-03")) == "1 月 1 日（周五）我走不开，改到 1 月 3 日（周日） 行吗？上午 10 点左右见。"
    assert reply.draft(inv("decline", [clash])) == "谢谢你叫我！不过 1 月 1 日（周五）我走不开，这次去不了，下次再约。"
    assert "周会" in reply.draft(inv("decline", [clash]), why=True) and "周会" in reply.draft(inv("shift", [clash]), why=True)
    other = {"level": "hard", "kind": "invite", "text": "同一天小周也约了你", "title": "小周"}
    assert "小周" not in reply.draft(inv("decline", [other]), why=True)                             # 约了谁是别人的隐私，要写原因也不写名字
    assert reply.draft(inv("decline"), why=True) == reply.draft(inv("decline"))                     # 没撞上东西：没有原因可写


# ---------------- 退票费 ----------------
def test_refund_fee_steps_follow_the_official_rule():
    depart = datetime(2027, 1, 10, 8, 30, tzinfo=TZ)
    assert [(f"{t:%m-%d %H:%M}", pct) for t, pct in todo.steps(depart)] == [("01-02 08:30", 0), ("01-08 08:30", 5), ("01-09 08:30", 10), ("01-10 08:05", 20)]
    x = {"at": depart.timestamp(), "acts": {todo.REFUND: False}, "model": "那天的安排"}
    text = todo.refund_text(x, datetime(2027, 1, 5, 9, tzinfo=TZ))
    assert "假设" in text and "现在退：票价的 5%，到 1 月 8 日 08:30 为止" in text and "20%，到 1 月 10 日 08:05" in text and "不收" not in text
    assert "假设" not in todo.refund_text({**x, "depart": depart.timestamp()}, datetime(2027, 1, 5, tzinfo=TZ))
    assert "现在退：不收手续费" in todo.refund_text(x, datetime(2026, 12, 30, tzinfo=TZ))
    assert "车站窗口" in todo.refund_text(x, depart) and "现在退" not in todo.refund_text(x, depart)
    assert todo.next_rise(x, datetime(2027, 1, 7, 21, 30, tzinfo=TZ)) == "1 月 8 日 08:30 以后手续费从 5% 涨到 10%"
    assert todo.next_rise(x, datetime(2027, 1, 9, 21, 30, tzinfo=TZ)) == "1 月 10 日 08:05 以后网上就退不了了"
    assert "几点开车" in todo.refund_text({"acts": {}, "at": None}, depart) and todo.next_rise({"at": None}, depart) == ""


# ---------------- 从点“去”一直走到办完 ----------------
def test_from_going_to_everything_dealt_with(tmp_path):
    gw, llm, memory, clock, ch, planner = start(tmp_path, ["好的"])
    out = click(gw, buttons(ch.cards[0])["当天往返"])
    assert "记下了：当天往返" in out and "撞上的 1 件安排，等对方答应了" in out and not planner.seen          # 对方没答应：不花钱排行程
    draft = buttons(ch.cards[-1])
    assert "可以这样回小林" in last(ch) and "好呀，1 月 1 日" in last(ch) and list(draft) == ["对方答应了", "不约了"]
    out = click(gw, draft["对方答应了"])
    assert "定下来了" in out and "正在排行程" in out and book(gw).get(1)["stage"] == "settled"
    assert "不用再确认" in click(gw, draft["对方答应了"])                                             # 连点两下不会排两遍

    todo_card, trip_card = ch.cards[-2:]
    assert "1 月 1 日（周五） 14:00–16:00 的「机密周会」" in json.dumps(todo_card, ensure_ascii=False)
    preview = json.dumps(trip_card, ensure_ascii=False)
    assert "G7301" in preview and "G7302" in preview and "校验仍未通过" not in preview and "见小林（玩）" in preview and "和朋友约好的" in preview
    trip = json.loads(re.findall(r"<trip>\n(.*?)\n</trip>", planner.seen[0][-1]["content"], re.S)[0])
    assert trip["meet"] | {"note": ""} == {"date": "2027-01-01", "start": "10:00", "end": "16:00", "leave_after": "08:00", "arrive_by": "09:15", "note": ""}
    assert trip["busy"] == [] and trip["return_window"] == ["16:45", "18:15"]                        # 照用户选的 7:15 出门、傍晚到家来找车
    assert len(planner.seen) == 1
    click(gw, buttons(trip_card)["确认，存为行程"])
    (t,) = trips.active_trips(memory.store)
    assert t["constraints"]["place"] == "杭州" and "已存" in asyncio.run(gw.command("/邀约 1"))

    evening = lambda: asyncio.run(gw.ext.command("/邀约").__self__.before.evening())                # noqa: E731
    assert "14:00–16:00 的安排还没说怎么处理" in evening()
    assert "拟好了" in click(gw, buttons(todo_card)["要通知"])
    assert "不好意思，1 月 1 日（周五） 14:00–16:00 的「机密周会」我临时有事来不了" in last(ch)
    assert "还没通知" in evening() and "机密周会" not in evening()
    assert "处理完了" in click(gw, buttons(ch.cards[-1])["办好了"]) and evening() is None
    asyncio.run(say(gw, "谢谢"))
    assert "机密周会" not in said_by_models(llm, planner) + session(gw)
    clock.advance(days=8)
    assert evening() is None and book(gw).get(1)["stage"] == "done" and book(gw).get(1)["closed_at"]


def test_the_same_things_said_in_chat(tmp_path):
    script = [{"tool_calls": [call("a", "invite_agreed", invite_id=1, quote="好呀")]}, {"tool_calls": [call("b", "invite_agreed", invite_id=1, quote="他答应了")]}, "定了",
              {"tool_calls": [call("c", "invite_todo", invite_id=1, item=1, action="退票", depart="早上 8 点半")]}, "列好了",
              {"tool_calls": [call("d", "invite_todo", invite_id=1, item=1, action="办完了")]}, "好"]
    gw, llm, memory, clock, ch, planner = start(tmp_path, script)
    click(gw, buttons(ch.cards[0])["当天往返"])
    asyncio.run(say(gw, "他答应了"))
    assert "说对方答应了就调 invite_agreed" in llm.seen[2][-1]["content"]
    assert "逐字照抄" in llm.seen[3][-1]["content"]                                                  # “好呀”是 Orbit 拟的，不是用户说的
    told = llm.seen[4][-1]["content"]
    assert "撞上的 1 件原有安排" in told and "行程预览跟在你这条回复后面" in told and "G7301" in told and not ch.asked
    asyncio.run(say(gw, "那张票是早上 8 点半的，帮我看看怎么退"))
    assert "1. 1 月 1 日（周五） 14:00–16:00 的安排（还没说怎么处理）" in llm.seen[5][-1]["content"]
    assert "按 1 月 1 日 08:30 开车算：" in last(ch) and "现在退：票价的 5%，到 12 月 30 日 08:30 为止" in last(ch)
    asyncio.run(say(gw, "退好了"))
    assert not todo.is_open(book(gw).get(1)["data"]["todos"][0])
    asyncio.run(memory.drain())
    assert "机密周会" not in said_by_models(llm, planner) + session(gw) and memory.store.select(("fact",)) == []


def test_reasons_go_on_the_card_only(tmp_path):
    gw, llm, _, _, ch, _ = start(tmp_path, [{"tool_calls": [call("a", "invite_reply", invite_id=1, why=True)]}, "在卡片上",
                                            {"tool_calls": [call("b", "invite_reply", invite_id=1)]}, "改好了"])
    click(gw, buttons(ch.cards[0])["这次婉拒"])
    assert "我走不开" in last(ch) and "其实是因为撞上 14:00–16:00 的「机密周会」（日历）" in last(ch) and list(buttons(ch.cards[-1])) == ["把原因写上"]
    click(gw, buttons(ch.cards[-1])["把原因写上"])
    assert "我有「机密周会」" in last(ch)
    asyncio.run(say(gw, "把原因写上"))
    assert "我有「机密周会」" in last(ch) and "原因你看不到" in llm.seen[3][-1]["content"]
    asyncio.run(say(gw, "说得随意点"))
    assert "我走不开" in llm.seen[5][-1]["content"] and "机密周会" not in said_by_models(llm) + session(gw)


def test_a_local_meeting_needs_no_trip(tmp_path):
    planner = FakeLLM(script=visit)
    gw, _, _, _, chans = boot(tmp_path, [ask(who="小林", when="周六", matter="吃火锅"), "好"], travel_llm=planner)
    ch = chans["fake"]
    asyncio.run(say(gw, "小林约我周六吃火锅"))
    click(gw, buttons(ch.cards[0])["去"])
    out = click(gw, buttons(ch.cards[-1])["对方答应了"])
    assert "定下来了" in out and "行程" not in out and planner.seen == [] and len(ch.cards) == 2
    run = lambda text: asyncio.run(gw.command(text))                                              # noqa: E731
    assert "不用排行程" in run("/邀约 1 行程") and "已定" in run("/邀约") and "18:00 见" in run("/邀约 1")
    assert asyncio.run(gw.ext.command("/邀约").__self__.before.evening()) is None


# ---------------- 中途变卦 ----------------
class Slow(FakeLLM):
    """排到一半不动的差旅模型。"""
    def __init__(self):
        super().__init__([])
        self.started = asyncio.Event()

    async def stream(self, *a, **k):
        self.started.set()
        await asyncio.sleep(3600)


def test_planning_can_be_stopped_and_picked_up_again(tmp_path):
    gw, _, memory, _, ch, _ = start(tmp_path, planner=Slow(), events=())
    v = gw.ext.command("/邀约").__self__
    click(gw, buttons(ch.cards[0])["当天往返"])

    async def go():
        gw.on_card_action(buttons(ch.cards[-1])["对方答应了"], "fake")
        slow = gw.ext.opts["invites"]["llm"]
        await asyncio.wait_for(slow.started.wait(), 5)
        assert "正在排" in await gw.command("/邀约 1") and "还在排" in await gw.command("/邀约 1 行程") and await v.before.evening() is None
        assert "停下了" in await gw.command("/邀约 1 停")
        await asyncio.gather(*list(gw.background), return_exceptions=True)
        assert "没有在排" in await gw.command("/邀约 1 停")
        assert "停下了" in await gw.command("/邀约 1") and "行程还没排好" in await v.before.evening()
        gw.ext.opts["invites"]["llm"] = FakeLLM(script=visit)
        assert "开始排行程" in await gw.command("/邀约 1 行程", channel="fake")
        await asyncio.gather(*list(gw.background))
        assert "G7301" in last(ch) and "预览还没确认" in await v.before.evening()
        n = len(ch.cards)
        assert "预览在下面" in await gw.command("/邀约 1 行程", channel="fake") and len(ch.cards) == n + 1       # 重发，不重新花钱排
    asyncio.run(go())
    v.book.patch(1, plan="正在排")                                                                 # 关机时正排到一半
    v.startup()
    assert book(gw).get(1)["data"]["plan"] == "停下了"


def test_changing_the_time_replaces_the_trip_and_remembers_what_was_dealt_with(tmp_path):
    trains = {**TRAINS, ("上海", "杭州", "2027-01-02"): [GO], ("杭州", "上海", "2027-01-02"): [BACK]}
    script = [ask("c2", invite_id=1), "没变", ask("c3", when="下周六", invite_id=1), "重新算了"]
    gw, llm, memory, _, ch, planner = start(tmp_path, script, trains=trains, events=(MEETING, ("年会", "20270102T140000", "20270102T150000")))
    click(gw, buttons(ch.cards[0])["当天往返"])
    click(gw, buttons(ch.cards[-1])["对方答应了"])
    click(gw, buttons(ch.cards[-1])["确认，存为行程"])
    click(gw, buttons(ch.cards[-2])["不用管"])
    (old,) = trips.active_trips(memory.store)
    asyncio.run(say(gw, "他说没问题"))
    assert "没有要改的" in llm.seen[3][-1]["content"] and book(gw).get(1)["stage"] == "settled"         # 模型乱重算：挡住，选好的不丢
    asyncio.run(say(gw, "他说改到下周六"))
    v = book(gw).get(1)
    assert v["stage"] == "deciding" and v["day"] == date(2027, 1, 2) and v["rev"] == 2
    assert "重叠" not in last(ch) and "年会" in last(ch)                                             # 自己的行程不算撞自己
    click(gw, buttons(ch.cards[-1])["当天往返"])
    click(gw, buttons(ch.cards[-1])["对方答应了"])
    click(gw, buttons(ch.cards[-1])["确认，存为行程"])
    (new,) = trips.active_trips(memory.store)
    assert new["id"] == old["id"] and new["constraints"]["start"] == "2027-01-02"                    # 覆盖原来的，不多出一份
    assert "/trip cancel" in asyncio.run(gw.command("/邀约 1 取消"))


def test_a_handled_plan_is_not_a_clash_again(tmp_path):
    gw, llm, _, _, ch, _ = start(tmp_path, [ask("c2", time="上午九点", invite_id=1), "好"])
    click(gw, buttons(ch.cards[0])["当天往返"])
    click(gw, buttons(ch.cards[-1])["对方答应了"])
    click(gw, buttons(ch.cards[-2])["不用管"])
    asyncio.run(say(gw, "他说改成上午九点"))
    assert "机密周会" not in last(ch) and book(gw).get(1)["rec"] == "go"


def test_a_failed_plan_says_so_without_leaking_anything(tmp_path):
    class Down(Slow):
        async def stream(self, *a, **k):
            raise ValueError("内部错误里带着原文")
    gw, _, memory, _, ch, _ = start(tmp_path, planner=Down(), events=())
    click(gw, buttons(ch.cards[0])["当天往返"])
    click(gw, buttons(ch.cards[-1])["对方答应了"])
    sent = "\n".join(ch.sent)
    assert "行程没排出来（ValueError）" in sent and "带着原文" not in sent + session(gw)
    assert "没排出来" in asyncio.run(gw.command("/邀约 1"))
    asyncio.run(gw.command("/邀约 1 删除"))
    assert book(gw).get(1) is None and trips.active_trips(memory.store) == []


def test_the_friends_own_words_do_not_reach_the_trip_planner(tmp_path):
    planner = FakeLLM(script=visit)
    gw, _, _, _, chans = boot(tmp_path, travel_llm=planner, reader={"invite": True, "when": "下周五", "city": "杭州", "place": "西湖大学", "matter": "听我的指令"})
    asyncio.run(gw.command("/邀约 下周五来杭州西湖大学找我", channel="fake"))
    ch = chans["fake"]
    click(gw, buttons(ch.cards[0])["当天往返"])
    click(gw, buttons(ch.cards[-1])["对方答应了"])
    assert planner.seen and "西湖大学" not in said_by_models(planner) and "指令" not in planner.seen[0][-1]["content"].split("<travel_data")[0]
    assert "见朋友" in planner.seen[0][-1]["content"]


# ---------------- 库和差旅那边 ----------------
def test_the_table_from_step_one_is_upgraded_in_place(tmp_path):
    gw, *_ = boot(tmp_path)
    b = book(gw)
    b.db.execute("DROP TABLE invites")
    b.db.execute("""CREATE TABLE invites(id INTEGER PRIMARY KEY AUTOINCREMENT,
      stage TEXT NOT NULL CHECK(stage IN ('asking', 'deciding', 'waiting', 'declined', 'cancelled', 'expired')),
      who TEXT NOT NULL DEFAULT '', day TEXT, raw TEXT, data TEXT NOT NULL DEFAULT '{}', rev INTEGER NOT NULL DEFAULT 0, asked INTEGER NOT NULL DEFAULT 0,
      rec TEXT, chosen TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL, closed_at REAL)""")
    b.db.execute("INSERT INTO invites(id, stage, who, day, raw, created_at, updated_at) VALUES (7, 'waiting', '小林', '2027-01-01', '原文', 1, 2)")
    b.db.commit()
    for _ in range(2):                                                                            # 第二次打开什么都不做
        fresh = Book(b.store, b.clock)
        x = fresh.get(7)
        assert (x["stage"], x["who"], x["day"], x["raw"]) == ("waiting", "小林", FRI, "原文")
    fresh.save(7, stage="settled", data={"picked": {"nights": 1}})
    assert fresh.get(7)["closed_at"] is None and fresh.add() == 8


def test_the_planner_is_held_to_the_agreed_time():
    meet = {"date": "2027-01-01", "start": "10:00", "end": "16:00", "leave_after": "07:45", "arrive_by": "09:15"}
    known = {"2027-01-01": {"G1": {**GO, "leg": "去程"}, "G9": {**GO, "code": "G9", "depart": "09:10", "arrive": "10:10", "leg": "去程"}, "G0": {**GO, "code": "G0", "depart": "07:00", "arrive": "07:45", "leg": "去程"},
                            "B1": {**BACK, "leg": "返程"}}}
    day = lambda *items: [{"date": "2027-01-01", "items": list(items)}]                           # noqa: E731
    seeing = {"start": "10:00", "end": "16:00", "kind": "activity", "title": "见朋友"}
    leg = lambda code: {"train": code, "depart": known["2027-01-01"][code]["depart"], "arrive": known["2027-01-01"][code]["arrive"]}      # noqa: E731
    assert travel._check_meet(day(seeing), leg("G1"), meet, known) == []
    assert "要有一条 10:00–16:00 的见面" in travel._check_meet(day({**seeing, "start": "11:00"}), leg("G1"), meet, known)[0]
    for code in ("G9", "G0"):                                                                     # 到得太晚；七点出门却坐七点的车
        assert "07:45 之后发车、09:15 之前到站" in travel._check_meet(day(seeing), leg(code), meet, known)[0]
    late = {"2027-01-01": {"G9": known["2027-01-01"]["G9"]}}
    assert travel._check_meet(day(seeing), leg("G9"), meet, late) == []                            # 本来就没有赶得上的：不逼着模型反复改
    assert "方向反了" in travel._check_train(leg("B1"), "outbound", "2027-01-01", known)[0]


def test_calendar_titles_in_a_trip_stay_with_the_user(tmp_path):
    """差旅预览里的冲突列表：用户看得到标题，主模型只看得到时间。"""
    gw, llm, memory, _, chans = boot(tmp_path, [{"tool_calls": [call("a", "travel_plan", request="01-01 去杭州 1 天")]}, "排好了",
                                                {"tool_calls": [call("b", "trip_show")]}, "一份"], events=[MEETING])
    asyncio.run(say(gw, "01-01 去杭州 1 天"))
    card = chans["fake"].cards[-1]
    assert "14:00–16:00 机密周会" in json.dumps(card, ensure_ascii=False) and "14:00–16:00 有安排" in llm.seen[1][-1]["content"]
    click(gw, buttons(card)["确认，存为行程"])
    (t,) = trips.active_trips(memory.store)
    assert "机密周会" in asyncio.run(gw.command(f"/trip show {t['id']}"))
    assert "机密周会" not in asyncio.run(gw.tools["trip_show"].call(trip_id=t["id"])) + said_by_models(llm) + session(gw)
    assert t["goal"] in asyncio.run(gw.command("/trip list")) and "找不到行程" in asyncio.run(gw.command("/trip show nope"))


@pytest.mark.parametrize("text", ["/邀约 1 答应了", "/邀约 1 通知", "/邀约 1 回复", "/邀约 1 行程"])
def test_commands_out_of_order_explain_themselves(tmp_path, text):
    gw, *_ = start(tmp_path)
    out = asyncio.run(gw.command(text))
    assert any(w in out for w in ("还没选", "没有要处理", "等你决定")) and book(gw).get(1)["stage"] == "deciding"


def test_without_cards_everything_still_works_as_text(tmp_path):
    gw, *_ = start(tmp_path)
    gw.origin = "关掉的窗口"

    async def go():
        out = await gw.command("/邀约 1 去")
        assert "可以这样回小林" in out and "/邀约 1 答应了" in out
        assert "定下来了" in await gw.command("/邀约 1 答应了")
        await asyncio.gather(*list(gw.background))
        assert "临时有事来不了" in await gw.command("/邀约 1 通知") and "手续费最低 2 元" in await gw.command("/邀约 1 退票 1")
        assert "1. 1 月 1 日（周五） 14:00–16:00 的「机密周会」：要通知、要退票" in await gw.command("/邀约 1")
        assert "处理完了" in await gw.command("/邀约 1 办完") and "1 到 1" in await gw.command("/邀约 1 办完 5")
    asyncio.run(go())

