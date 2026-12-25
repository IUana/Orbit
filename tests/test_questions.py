"""疑问能标成弄懂、过几天再提、不管了：命令、模型工具、任务页和飞书按钮走同一段代码。"""
import asyncio
from datetime import datetime

import pytest

from helpers import call, make_gateway, say
from myagent.extensions.learning.questions import add_question, list_shelved_questions
from myagent.tools import ToolError

DAY = 86400


def setup(tmp_path, script=()):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, list(script), start=datetime(2026, 12, 1, 21, 0))
    with memory.store.db:
        memory.store.db.execute("INSERT INTO spots(id, title, level, half_life_days, created_at) VALUES ('sp-dpo', 'DPO 损失', 1, 1, ?)",
                                (clock.time(),))
    a = add_question(memory.store, clock, spot_id="sp-dpo", text="beta 调大以后为什么更保守？")
    b = add_question(memory.store, clock, spot_id="sp-dpo", text="参考模型要不要一起更新？")
    return gw, memory.store, clock, chans, a, b


def cmd(gw, text):
    return asyncio.run(gw.command(text))


def shelved(gw, clock):
    return [q["id"] for q in list_shelved_questions(gw.memory.store, clock)]


def test_same_question_is_kept_once(tmp_path):
    gw, store, clock, _, a, _ = setup(tmp_path)
    clock.advance(days=6)
    assert add_question(store, clock, spot_id="sp-dpo", text=" Beta 调大以后为什么更保守？ ") == a
    clock.advance(days=2)
    assert a not in shelved(gw, clock)          # 刚又聊到过，重新算 7 天
    cmd(gw, f"/疑问 done {a}")
    assert add_question(store, clock, spot_id="sp-dpo", text="beta 调大以后为什么更保守？") != a       # 解决以后又卡住，是新的一条


def test_command_marks_by_id_or_a_few_words(tmp_path):
    gw, _, clock, _, a, b = setup(tmp_path)
    listing = cmd(gw, "/疑问")
    assert a in listing and "DPO 损失" in listing and "12-01 记下" in listing and "用法" in listing
    clock.advance(days=8)
    assert shelved(gw, clock) == [a, b]
    assert "已解决" in cmd(gw, "/疑问 done 更保守") and shelved(gw, clock) == [b]
    assert "不管了" in cmd(gw, f"/疑问 close {b}") and shelved(gw, clock) == []
    assert "没有还没解决的疑问" in cmd(gw, "/疑问")
    assert "重新打开" in cmd(gw, "/疑问 reopen 更保守") and a in cmd(gw, "/疑问")
    assert "没找到疑问" in cmd(gw, "/疑问 done 完全无关") and "用法" in cmd(gw, "/疑问 done")


def test_ambiguous_words_ask_for_the_id(tmp_path):
    gw, _, _, _, a, b = setup(tmp_path)
    out = cmd(gw, "/疑问 done ？")
    assert "好几条" in out and a in out and b in out and a in cmd(gw, "/疑问")


def test_snooze_comes_back_on_the_promised_day(tmp_path):
    gw, _, clock, _, a, b = setup(tmp_path)
    clock.advance(days=8)
    assert "12-12 之前不提" in cmd(gw, f"/疑问 snooze {a} 3")
    assert shelved(gw, clock) == [b] and "12-12 再提" in cmd(gw, "/疑问")
    clock.advance(days=3)
    assert shelved(gw, clock) == [a, b]          # 以前会再放满 7 天
    assert "1 到 365" in cmd(gw, f"/疑问 snooze {a} 900")


def test_model_marks_what_the_user_said_without_a_card(tmp_path):
    gw, store, clock, chans, a, b = setup(tmp_path, [
        {"content": None, "tool_calls": [call("1", "question_update", question_id="更保守", action="done")]}, {"content": "好，标成弄懂了。"}])
    asyncio.run(say(gw, "beta 为什么更保守那个疑问我弄懂了"))
    assert chans["fake"].asked == [] and chans["fake"].replies == ["好，标成弄懂了。"]
    assert store.db.execute("SELECT status FROM questions WHERE id = ?", (a,)).fetchone()[0] == "resolved"
    with pytest.raises(ToolError, match="action 只能是"):
        asyncio.run(gw.tools["question_update"].call(question_id=b, action="forget"))


def test_evening_message_offers_the_three_choices(tmp_path):
    gw, _, clock, chans, a, b = setup(tmp_path)
    clock.advance(days=8)
    msg = asyncio.run(gw.jobs.evening(deliver=False))
    assert "搁置超过 7 天的疑问" in msg["text"] and f"`{a}`" in msg["text"] and "/疑问 done|snooze|close" in msg["text"]
    values = [x["value"] for e in msg["card"]["elements"] for x in e.get("actions", []) if x["value"]["kind"] == "question_mark"]
    assert [(v["question_id"], v["action"]) for v in values] == [(q, act) for q in (a, b) for act in ("done", "snooze", "close")]
    assert "已解决" in gw.on_card_action(values[0])["text"] and "不提这条疑问" in gw.on_card_action(values[4])["text"]
    assert shelved(gw, clock) == []


def test_evening_buttons_are_left_out_where_a_card_takes_one_click(tmp_path):
    gw, _, clock, chans, *_ = setup(tmp_path)
    clock.advance(days=8)
    chans["fake"].one_click_cards = True             # 本机客户端：在任务页上点
    msg = asyncio.run(gw.jobs.evening(deliver=False))
    assert msg["card"] is None and "搁置超过 7 天的疑问" in msg["text"]


def test_tasks_page_lists_and_updates_questions(tmp_path):
    gw, _, _, _, a, b = setup(tmp_path)
    page = asyncio.run(gw.request({"type": "tasks_overview"}))
    assert [(q["id"], q["spot"], q["snooze_until"]) for q in page["questions"]] == [(a, "DPO 损失", None), (b, "DPO 损失", None)]
    res = asyncio.run(gw.request({"type": "question_update", "id": a, "action": "done"}))
    assert res["type"] == "tasks_result" and "已解决" in res["text"] and [q["id"] for q in res["questions"]] == [b] and "tasks" in res
    assert asyncio.run(gw.request({"type": "question_update", "id": "没有", "action": "done"}))["type"] == "error"
