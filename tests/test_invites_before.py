"""D85 社交邀约第 3 步：出发前核对、早晚报、任务页、成绩。人名、学校都是编的。"""
import asyncio
import json
from datetime import datetime, timedelta

import pytest

from helpers import OfflineSources, feed_calendar, make_gateway, say
from myagent.extensions.invites import before, compare, todo
from myagent.extensions.travel import trips
from myagent.llm import FakeLLM
from test_invites import FRI, START, TRAINS, ask, book, buttons, click, ics
from test_invites_follow import GOES, MEETING, last, said_by_models, session, visit

NEW = ("机密组会", "20270101T110000", "20270101T120000")
CLEAR = [{"date": "2027-01-01", "text": "多云", "tmax": 12.0, "tmin": 4.0, "rain": 10}]
RAIN = [{"date": "2027-01-01", "text": "小雨", "tmax": 9.4, "tmin": 5.2, "rain": 80}]


def settled(tmp_path, *, events=(), weather=None, said=GOES, asked=None, choose="当天往返", confirm=False, **kw):
    """一直走到“对方答应了”。events 是一个会变的日历：测试里往里加东西。"""
    cal = list(events)
    planner = FakeLLM(script=visit)
    src = OfflineSources(trains=TRAINS, weather=weather)
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [asked or ask(who="小林", when="下周五", city="杭州", matter="玩"), "看卡片", "好"], start=START, travel_llm=planner,
                                                 travel_sources=src, ext={"PA_HOME_CITY": "上海", "CAL_ICS_URLS": "https://cal.example/x.ics"}, **kw)
    feed_calendar(gw, lambda url: ics(*cal))
    ch = chans["fake"]
    asyncio.run(say(gw, said))
    click(gw, buttons(ch.cards[0])[choose])
    click(gw, buttons(ch.cards[-1])["对方答应了"])
    if confirm:
        click(gw, buttons(ch.cards[-1])["确认，存为行程"])
    return gw, llm, memory, clock, ch, planner, cal, src


def ext(gw):
    return gw.ext.command("/邀约").__self__


def at(clock, *when):
    """把钟拨到哪一刻。"""
    clock.advance(seconds=(datetime(*when, tzinfo=clock.now().tzinfo) - clock.now()).total_seconds())


def evening(gw):
    return asyncio.run(ext(gw).before.evening())


def morning(gw):
    return asyncio.run(ext(gw).before.morning())


# ---------------- 新撞上的、日历上没了的 ----------------
def test_nothing_changed_means_nothing_said(tmp_path):
    gw, _, _, clock, ch, _, _, _ = settled(tmp_path, confirm=True)
    n = len(ch.sent)
    for _ in range(3):
        clock.advance(days=1)
        assert morning(gw) is None and evening(gw) is None
    assert len(ch.sent) == n


def test_a_meeting_added_later_is_caught_and_can_be_handled(tmp_path):
    gw, llm, _, clock, ch, planner, cal, _ = settled(tmp_path, confirm=True)
    cal += [NEW, ("晚上的课", "20270101T200000", "20270101T210000")]                                # 后一件不在外出的时段里
    clock.advance(days=1)
    text = morning(gw)
    assert "新撞上：1 月 1 日（周五） 11:00–12:00 的安排还没说怎么处理" in text and "机密" not in text and "20:00" not in text
    assert morning(gw) is None                                                                     # 说过的早上不重复
    assert "还没说怎么处理" in evening(gw)                                                           # 没处理的晚上接着提
    asyncio.run(gw.command("/邀约 1", channel="fake"))
    assert "「机密组会」" in last(ch)                                                                # 看详情时补一张卡片
    assert "拟好了" in click(gw, buttons(ch.cards[-1])["要通知"])
    click(gw, buttons(ch.cards[-1])["办好了"])
    assert evening(gw) is None and morning(gw) is None
    asyncio.run(say(gw, "谢谢"))
    assert "机密组会" not in said_by_models(llm, planner) + session(gw)
    assert book(gw).get(1)["data"]["asks"] == 3                                                   # 选去不去、行程、后来这一件


def test_things_that_left_the_calendar_are_dropped_but_tickets_are_not(tmp_path):
    second = ("培训", "20270101T130000", "20270101T133000")
    gw, _, _, clock, ch, _, cal, _ = settled(tmp_path, events=[MEETING, second], confirm=True)
    asyncio.run(gw.command("/邀约 1 退票 2"))
    cal.clear()
    text = evening(gw)
    assert "13:00–13:30 的安排已经不在日历上了，不用再管" in text
    assert "14:00–16:00 的安排票还没退" in text and text.count("不在日历上") == 1                      # 日历删了，票还在手里
    later = evening(gw)
    assert "不在日历上" not in later and "票还没退" in later


def test_an_unreadable_calendar_drops_nothing_and_is_mentioned_on_the_last_day(tmp_path):
    gw, _, _, clock, _, _, _, _ = settled(tmp_path, events=[MEETING], confirm=True, weather=CLEAR)

    def down(url):
        raise OSError("https://cal.example/x.ics")
    feed_calendar(gw, down)
    assert "没读到" not in evening(gw) and book(gw).get(1)["data"]["todos"][0]["acts"] is None
    at(clock, 2026, 12, 31, 21, 30)
    text = evening(gw)
    assert "日历没读到（OSError）" in text and "cal.example" not in text


def test_writing_it_down_yourself_is_not_a_clash(tmp_path):
    gw, _, _, clock, _, _, cal, _ = settled(tmp_path, confirm=True)
    cal += [("去杭州见小林", "20270101T080000", "20270101T180000"), ("G7301 上海虹桥-杭州东", "20270101T080000", "20270101T090000")]
    assert morning(gw) is None
    cal.append(("杭州客户来访", "20270101T100000", "20270101T110000"))
    assert "10:00–11:00" in morning(gw)


@pytest.mark.parametrize("title, same", [("见小林", True), ("去杭州", True), ("G7301次 上海虹桥-杭州东", True), ("杭州客户来访", False), ("组会", False), ("失去杭州市场的复盘", True)])
def test_what_counts_as_the_visit_itself(title, same):
    assert compare.same_thing(title, "小林", "杭州") is same                                          # 最后一个会认错，知道有这个限制


def test_two_visits_do_not_report_each_other_twice(tmp_path):
    gw, _, memory, clock, ch, _, _, _ = settled(tmp_path, confirm=True)
    b = book(gw)
    first = b.get(1)
    other = b.add()
    b.save(other, stage="settled", who="小周", day=FRI, chosen="go", rec="go", data={**first["data"], "plans": [], "todos": []})
    assert "小周" not in (morning(gw) or "") and all(t["kind"] != "invite" for t in b.get(1)["data"]["todos"])
    assert all(t["kind"] != "trip" for t in b.get(other)["data"]["todos"])


# ---------------- 天气、出门时间 ----------------
def test_weather_is_looked_up_the_night_before_and_only_said_when_it_matters(tmp_path):
    gw, _, _, clock, _, _, _, src = settled(tmp_path, weather=RAIN, confirm=True)
    at(clock, 2026, 12, 30, 21, 30)
    assert evening(gw) is None
    at(clock, 2026, 12, 31, 21, 30)
    text = evening(gw)
    assert "杭州 1 月 1 日小雨 5~9℃，降水概率 80%" in text and "明天07:15 出门" in text
    at(clock, 2027, 1, 1, 6, 30)
    assert morning(gw) is None                                                                     # 昨晚说过了


def test_plain_weather_is_not_news(tmp_path):
    gw, _, _, clock, _, _, _, _ = settled(tmp_path, weather=CLEAR, confirm=True)
    at(clock, 2026, 12, 31, 21, 30)
    assert "多云" not in evening(gw) and book(gw).get(1)["data"]["weather"] is True


@pytest.mark.parametrize("row, said", [
    ({"text": "晴", "tmax": 36.0, "tmin": 27.0, "rain": 0}, True), ({"text": "晴", "tmax": 5.0, "tmin": -3.0, "rain": 0}, True), ({"text": "阴", "tmax": 9.0, "tmin": 3.0, "rain": 60}, True),
    ({"text": "雾", "tmax": 9.0, "tmin": 3.0, "rain": 0}, True), ({"text": "晴", "tmax": 20.0, "tmin": 10.0, "rain": 0}, False), ({"text": "未知", "tmax": None, "tmin": None, "rain": None}, False)])
def test_which_weather_is_worth_a_line(row, said):
    assert before.worth_saying(row) is said
    assert before.sky({**row, "date": "2027-01-01"}).startswith("1 月 1 日")


def test_failed_weather_is_tried_again_in_the_morning(tmp_path):
    gw, _, _, clock, _, _, _, src = settled(tmp_path, confirm=True)
    at(clock, 2026, 12, 31, 21, 30)
    assert "杭州的天气没查到" in evening(gw)
    src.weather_rows = RAIN
    at(clock, 2027, 1, 1, 6, 30)
    assert "小雨" in morning(gw)


LOCAL = {"said": "小林约我下周五吃火锅", "asked": ask(who="小林", when="下周五", matter="吃火锅"), "choose": "去"}


def test_local_meetings_show_up_in_the_morning_agenda(tmp_path):
    gw, _, _, clock, ch, planner, _, _ = settled(tmp_path, **LOCAL)
    v = ext(gw)
    at(clock, 2026, 12, 31, 21, 30)
    assert evening(gw) is None and v.before.agenda() == []                                         # 天气没查到不说：本地的，看窗外就行
    at(clock, 2027, 1, 1, 7, 30)
    assert v.before.agenda() == ["- `18:00` 见小林（上海），约 17:00 出门"]
    msg = asyncio.run(gw.jobs.morning(deliver=False))
    assert "`18:00` 见小林" in msg["text"] and "🤝" not in msg["text"]
    at(clock, 2027, 1, 1, 15, 0)
    assert v.before.urgent() == []                                                                 # 早报提过了，不再占第 3 条


def test_agreed_after_the_morning_brief_uses_the_third_slot_once(tmp_path):
    gw, _, _, clock, ch, _, _, _ = settled(tmp_path, said="小林约我今天晚上吃火锅", asked=ask(who="小林", when="今天", time="晚上", matter="吃火锅"), choose="去")
    v = ext(gw)
    (x,) = book(gw).list("settled")
    leave = datetime.fromisoformat(x["data"]["picked"]["leave"])
    assert v.before.urgent() == []                                                                 # 还早
    clock.advance(seconds=(leave - timedelta(hours=2) - clock.now()).total_seconds())
    (u,) = v.before.urgent()
    assert "出发提醒" in u["text"] and "见小林" in u["text"] and u["source"] == "invite"
    assert asyncio.run(gw.jobs.urgent()) == 1 and "出发提醒" in ch.sent[-1]
    assert asyncio.run(gw.jobs.urgent()) == 0


def test_a_saved_trip_is_announced_by_the_trip_not_twice(tmp_path):
    gw, _, memory, clock, _, _, _, _ = settled(tmp_path, confirm=True)
    at(clock, 2027, 1, 1, 5, 30)
    v = ext(gw)
    assert v.before.agenda() == [] and v.before.urgent() == [] and len(trips.due_departures(memory.store, clock)) == 1


def test_leaving_before_the_morning_brief_is_said_the_night_before(tmp_path):
    gw, _, _, clock, _, _, _, _ = settled(tmp_path, weather=CLEAR)
    at(clock, 2026, 12, 31, 21, 30)
    text = evening(gw)
    assert "明天07:15 出门" in text and "行程预览还没确认" in text                                      # 早报 7:30 才发
    at(clock, 2027, 1, 1, 5, 30)
    assert ext(gw).before.urgent() == []


def test_an_open_question_is_raised_once_the_night_before(tmp_path):
    gw, _, _, clock, ch, _, _, _ = settled(tmp_path, confirm=True)
    b = book(gw)
    b.save(1, stage="waiting")
    at(clock, 2026, 12, 30, 21, 30)
    assert evening(gw) is None
    at(clock, 2026, 12, 31, 21, 30)
    assert "就在明天，还没定（等朋友回话）" in evening(gw)


def test_nights_away_finish_after_coming_back(tmp_path):
    gw, _, _, clock, _, _, _, _ = settled(tmp_path, weather=CLEAR, confirm=True)
    b = book(gw)
    d = b.get(1)["data"]
    b.patch(1, picked={**d["picked"], "nights": 1, "home": "2027-01-02T18:00:00+08:00"})
    at(clock, 2027, 1, 2, 7, 30)
    assert morning(gw) is None and b.get(1)["stage"] == "settled"                                  # 已经出门了，不再核对
    at(clock, 2027, 1, 3, 7, 30)
    assert morning(gw) is None and b.get(1)["stage"] == "done"


# ---------------- 任务页、漏了、成绩 ----------------
def test_the_tasks_page_lists_invites_by_stage(tmp_path):
    gw, _, _, clock, ch, _, _, _ = settled(tmp_path, events=[MEETING], confirm=True)
    b = book(gw)
    b.save(b.add(), stage="asking", who="小周", data={"ask": {**b.get(1)["data"]["ask"], "who": "小周", "day": None}})
    page = lambda: asyncio.run(gw.request({"type": "tasks_overview"}))["invites"]                 # noqa: E731
    first, second = page()
    assert (first["stage"], first["note"]) == ("asking", "还差：是哪一天") and second["title"] == "小林 · 1 月 1 日（周五） · 杭州"
    assert second["note"] == "10:00 见，行程已存" and second["todos"][0]["undecided"] and "机密周会" in second["todos"][0]["text"]
    do = lambda **kw: asyncio.run(gw.request({"type": "invite_update", **kw}))                    # noqa: E731
    asyncio.run(gw.command("/邀约 1 通知"))
    out = do(id=1, action="done", n=1)
    assert "处理完了" in out["text"] and out["invites"][1]["todos"][0]["open"] is False
    assert do(id=1, action="agreed")["type"] == "error" and do(id=9, action="cancel")["type"] == "error" and do(id=1, action="done", n=7)["type"] == "error"
    assert "已取消" in do(id=2, action="cancel")["text"] and len(page()) == 1
    at(clock, 2027, 1, 3, 9, 0)
    assert [x["stage"] for x in page()] == ["done"] and page()[0]["todos"] == []
    clock.advance(days=8)
    assert page() == []


def test_a_missed_clash_is_counted_and_handled(tmp_path):
    gw, llm, _, _, ch, planner, _, _ = settled(tmp_path, confirm=True)
    out = asyncio.run(gw.command("/邀约 1 漏了 周五下午的面试", channel="fake"))
    assert "是我漏的" in out and "周五下午的面试" in last(ch)
    click(gw, buttons(ch.cards[-1])["要通知"])
    assert "周五下午的面试" in last(ch) and "用户后来补上的一件安排还没通知" in evening(gw)
    asyncio.run(say(gw, "好"))
    assert "面试" not in said_by_models(llm, planner) + session(gw)
    assert "漏了哪件" in asyncio.run(gw.command("/邀约 1 漏了"))
    score = asyncio.run(gw.command("/邀约 成绩"))
    assert "选过的邀约 1 条" in score and "平均每条 2 次" in score and "漏掉的冲突：1 处" in score and "没按建议选：0 次" in score


def test_score_counts_changed_recommendations(tmp_path):
    gw, _, _, _, _, _, _, _ = settled(tmp_path, events=[MEETING], confirm=True)                     # 建议换时间，用户选了原样去
    score = asyncio.run(gw.command("/邀约 成绩"))
    assert "没按建议选：1 次" in score and "你选了“当天往返”" in score
    asyncio.run(gw.command("/邀约 1 删除"))
    assert "还没有选过" in asyncio.run(gw.command("/邀约 成绩"))


def test_said_items_survive_a_new_time():
    item = todo.said("组会")
    assert todo.build({"impacts": []}, [item]) == [item] and json.dumps(item, ensure_ascii=False)
