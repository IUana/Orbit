"""规则守住了没有（D89 第 2 次）：再犯怎么数、下次提醒、犯满三次商量、说过两次才问、搬旧的纠正、记忆页。"""
import asyncio
import json
from datetime import datetime

import pytest

from myagent.llm import FakeLLM
from myagent.personal import memory_view, rule_tidy, rule_watch, rules
from myagent.personal.daily.checkin import compose_evening
from myagent.personal.memory.facts import EXTRACT_PROMPT, extract_facts
from myagent.tools import ToolError
from helpers import FakeChannel, Router, call, make_gateway, say

TABLE = "| 项 | 值 |\n|---|---|\n| a | 1 |"


def gateway(tmp_path, script=(), *args, **kw):
    tmp_path.mkdir(exist_ok=True)
    got = make_gateway(tmp_path, list(script), *args, start=datetime(2026, 12, 9, 15, 0), **kw)
    got[0].origin = "fake"
    return got


def rule(gw, text="别用表格", occasion="所有回复", quote="以后别用表格", **kw):
    store = gw.memory.store
    r = rules.add(store, gw.clock, rules.check(store, text=text, occasion=occasion, quote=quote, **kw))
    gw.clock.advance(minutes=1)
    return r


def talk(gw, *texts, rotate=False):
    async def go():
        for t in texts:
            await say(gw, t)
            gw.clock.advance(minutes=1)
        if rotate:
            gw.rotate()
            await gw.memory.drain()
    asyncio.run(go())


def tally(gw, rule_id=1):
    c = rule_watch.counts(gw.memory.store).get(rule_id)
    return (c["code"], c["user"]) if c else (0, 0)


def user_messages(llm):
    return [m["content"] for m in llm.seen[-1] if m["role"] == "user"]


def broke(gw, times, rule_id=1):
    """直接记几次代码查出的。"""
    for _ in range(times):
        gw.clock.advance(minutes=1)
        rule_watch._record(gw.memory.store, gw.clock, rule_id, "code", session="s", at=gw.clock.time(), what="用了表格")


def click(gw, card, label):
    button = next(b for e in card["elements"] for b in e.get("actions", []) if b["text"]["content"] == label)
    return gw.on_card_action(button["value"], "fake")


def cards(chans):
    """发出去的卡片（FakeChannel 记的是卡片本身，或者 (卡片, 文字)）。"""
    return [c[0] if isinstance(c, tuple) else c for c in chans["fake"].cards]


# ---------------- 代码查得出的 ----------------
@pytest.mark.parametrize("text, reply, said, what", [
    ("别用表格", TABLE, "比较一下 A 和 B", "用了表格"),
    ("回复里不要再出现表格和加粗", "**重点**在这", "说说看", "用了加粗"),
    ("不要用 emoji", "好的 ✅", "在吗", "用了表情"),
    ("不要分点", "- 一\n- 二\n- 三", "说说看", "列成了一条一条"),
    ("回答控制在 50 字以内", "字" * 80, "说说看", "写了约 80 字"),
    ("用中文回答", "word " * 40, "说说看", "没有用中文"),
    ("别说“总之”", "总之就是这样", "说说看", "又说了“总之”"),
    ("不要以“好的”开头", "好的，我来看看", "说说看", "又说了“好的”"),
    # 守住了，或者说的不是这回事
    ("别用表格", "分两段说", "比较一下", ""),
    ("不要以“好的”开头", "这样就是好的", "说说看", ""),
    ("回答控制在 50 字以内", "字" * 58, "说说看", ""),
    ("别用表格", "```\n" + TABLE + "\n```", "看看这段", ""),
    # 用户这一轮自己要的
    ("别用表格", TABLE, "用表格列一下", ""),
    ("回答控制在 50 字以内", "字" * 80, "详细讲讲", ""),
    ("别说“总之”", "“总之”是总结的意思", "“总之”是什么词性", ""),
])
def test_what_the_code_can_see_in_a_reply(text, reply, said, what):
    assert rule_watch.broken(text, reply, said) == what


@pytest.mark.parametrize("text", ["先说直觉再推导", "能用表格就用表格", "别忘了用表格", "内容少就别用表格", "如果只有两项，不要用表格", "表格别超过三列",
                                  "结论 50 字以内", "不要用太多表格", "讲公式时别用表格", "不要用标题党的写法", "别叫我“老师”"])
def test_rules_the_code_should_not_judge(text):
    assert rule_watch.checks(text) == []


# ---------------- 数 ----------------
def test_a_broken_rule_is_counted_and_carried_next_to_the_users_words(tmp_path):
    gw, llm, memory, *_ = gateway(tmp_path, [TABLE] + ["好"] * 7)
    rule(gw)
    talk(gw, "比较一下 A 和 B")
    assert tally(gw) == (1, 0)
    for i in range(rule_watch.CARRY):
        talk(gw, f"第 {i} 句")
        assert "<rule_reminder" in user_messages(llm)[-1] and "[1] 所有回复：别用表格" in user_messages(llm)[-1]
    assert "<rule_reminder hint" not in llm.seen[-1][0]["content"]                  # 不进 system prompt
    session = gw.main_agent().session
    assert "<rule_reminder" in str(session.events) and "<rule_reminder" not in str(session.user_turns())   # 进会话日志，不算用户原话
    talk(gw, "再来一句")
    assert "<rule_reminder" not in user_messages(llm)[-1] and tally(gw) == (1, 0)


def test_only_a_finished_reply_to_the_user_in_the_right_occasion_counts(tmp_path):
    gw, llm, memory, *_ = gateway(tmp_path, [TABLE, TABLE, {"tool_calls": [call("c1", "rule_list")]}, TABLE, TABLE])
    rule(gw, occasion="讲知识")
    talk(gw, "帮我订个闹钟")
    assert tally(gw) == (0, 0)
    talk(gw, "解释一下注意力")
    assert tally(gw) == (1, 0)
    rules.move(memory.store, 1, "办事")
    talk(gw, "看看我的规则")                       # 用了工具才算办事
    assert tally(gw) == (2, 0)
    talk(gw, "嗯嗯")
    assert tally(gw) == (2, 0)
    turn = gw.turn
    turn.error = "cancelled"
    rules.move(memory.store, 1, "所有回复")
    rule_watch.after_turn(memory.store, gw.clock, turn)
    turn.error, turn.from_user = None, False
    rule_watch.after_turn(memory.store, gw.clock, turn)
    assert tally(gw) == (2, 0)
    turn.from_user = True
    rule_watch.after_turn(memory.store, gw.clock, turn)
    assert tally(gw) == (3, 0)


def test_the_turn_that_sets_the_rule_is_not_judged_by_it(tmp_path):
    said = "以后别加那些小图标"                      # 话里没有 emoji 这个词，不会被当成“用户自己要的”
    add = {"tool_calls": [call("c1", "rule_add", text="不要用 emoji", occasion="所有回复", quote=said)]}
    gw, *_ = gateway(tmp_path, [add, "好的 ✅"], Router(extract=[{"facts": [], "asks": [{"quote": said, "same": "r1"}]}]))
    talk(gw, said)
    assert tally(gw) == (0, 0) and len(rules.current(gw.memory.store)) == 1


def missed(quote, rule_id=1):
    return {"tool_calls": [call("c1", "rule_update", rule_id=rule_id, action="missed", quote=quote)]}


def test_the_users_complaint_and_the_codes_finding_are_one_break(tmp_path):
    same = {"facts": [], "asks": [{"quote": "怎么又用表格", "same": "r1"}]}
    gw, llm, memory, *_ = gateway(tmp_path, [TABLE, missed("怎么又用表格"), "改成两段", "好"], Router(extract=[{"facts": []}, same]))
    rule(gw)
    talk(gw, "比较一下 A 和 B", "怎么又用表格")        # 代码查出一次；用户说的是同一次；后台抽取又认出这句
    assert tally(gw) == (1, 0)
    assert "这一次已经记过了" in str(llm.seen[-1]) and memory.store.db.execute("SELECT quote FROM rule_breaks").fetchone()[0] == "怎么又用表格"


def test_what_only_the_user_can_tell_is_counted_apart(tmp_path):
    same = {"facts": [], "asks": [{"quote": "说了先讲直觉", "same": "r1"}]}
    gw, llm, *_ = gateway(tmp_path, ["公式是……", missed("说了先讲直觉"), "直觉是……", "嗯", "好", missed("你又忘了"), "好", "嗯"],
                          Router(extract=[{"facts": []}, same, {"facts": []}, {"facts": [], "asks": [{"quote": "又没先讲直觉", "same": "r1"}]}]))
    rule(gw, "先说直觉再推导", "讲知识", "以后先说直觉")
    talk(gw, "讲讲策略梯度", "说了先讲直觉")
    assert tally(gw) == (0, 1) and "记了一次" in str(llm.seen[-1])                   # 工具和后台认的是同一句
    talk(gw, "讲讲 PPO", "又没先讲直觉啊")
    assert tally(gw) == (0, 2)                                                      # 对话模型没记，后台补上
    talk(gw, "行吧")
    assert "不是用户刚说过的话" in str(llm.seen[-1]) and tally(gw) == (0, 2)          # 编的原话不算
    key = "又没先讲直觉 sk-" + "a1B2" * 10
    talk(gw, key)
    assert rule_watch.pointed(gw.memory.store, gw.clock, rules.get(gw.memory.store, 1), key, gw.main_agent().session)
    assert tally(gw) == (0, 3) and "sk-" not in str([tuple(r) for r in gw.memory.store.db.execute("SELECT * FROM rule_breaks")])


def test_typed_command_marks_the_reply_in_front_of_you(tmp_path):
    gw, *_ = gateway(tmp_path, ["公式是……", TABLE])
    rule(gw, "先说直觉再推导", "讲知识", "以后先说直觉")
    talk(gw, "讲讲策略梯度")
    run = lambda text: asyncio.run(gw.command(text))
    assert "记了一次" in run("/规则 又犯 1") and "你指出 1 次" in run("/规则") and "已经记过" in run("/规则 又犯 1")
    assert tally(gw) == (0, 1)


def test_the_count_never_claims_more_than_it_knows(tmp_path):
    gw, *_ = gateway(tmp_path)
    a, b = rule(gw), rule(gw, "先说直觉", "讲知识")
    assert rule_watch.tally(a, None) == "记下以后没再犯" and rule_watch.tally(b, None) == "还没听你说又犯过"
    broke(gw, 2)
    assert rule_watch.tally(a, rule_watch.counts(gw.memory.store)[1]) == "记下以后又犯了 2 次（代码查出 2 次）"


# ---------------- 犯满三次 ----------------
def evening(gw):
    return asyncio.run(compose_evening(gw.ext, gw.memory.store, None, gw.clock))


def test_three_breaks_are_brought_up_once_in_the_evening(tmp_path):
    gw, *_ = gateway(tmp_path)
    rule(gw), rule(gw, "不要加粗")
    broke(gw, 2)
    assert "老没守住" not in evening(gw)["text"]
    broke(gw, 1), broke(gw, 4, rule_id=2)
    msg = evening(gw)
    assert "不要加粗" in msg["text"] and "4 次" in msg["text"] and "别用表格" not in msg["text"]     # 一晚一条，犯得多的先来
    assert "不要加粗" in evening(gw)["text"]                                    # 只是预览，没发出去，不算问过
    [fn() for fn in msg["sent"]]
    msg = evening(gw)
    assert "别用表格" in msg["text"] and "不要加粗" not in msg["text"]
    [fn() for fn in msg["sent"]]
    broke(gw, 2)
    assert "老没守住" not in evening(gw)["text"]                                 # 没回也不追问
    broke(gw, 1)
    assert "记下以后又犯了 6 次" in evening(gw)["text"]                           # 总数照实说


def test_buttons_keep_stop_or_reword(tmp_path):
    reword = {"tool_calls": [call("c1", "rule_add", text="表格最多三列", occasion="所有回复", quote="换成表格最多三列", replaces="1")]}
    gw, llm, memory, *_ = gateway(tmp_path, [reword, "好", "在", "在"])
    rule(gw)
    broke(gw, 3)
    card = evening(gw)["card"]
    assert "留着" in click(gw, card, "留着")["text"] and rules.current(memory.store)
    with pytest.raises(ToolError, match="没说以后都这样"):                          # 没在商量的时候，照旧要说“以后”
        gw.main_agent().session.add_message({"role": "user", "content": "x"}, raw="换成表格最多三列")
        gw.actions.get("rule_add").tool_guard(text="表格最多三列", occasion="所有回复", quote="换成表格最多三列", replaces="1")
    assert "想改成什么样" in click(gw, card, "换说法")["text"]
    gw.clock.advance(minutes=1)
    talk(gw, "换成表格最多三列")
    assert "<rule_rewording>" in user_messages(llm)[-1] and "replaces=1" in user_messages(llm)[-1]
    assert [r["text"] for r in rules.current(memory.store)] == ["表格最多三列"] and tally(gw, 2) == (0, 0)     # 新说法从头数
    talk(gw, "在吗")
    assert "<rule_rewording>" not in user_messages(llm)[-1]                     # 改完就不再提示
    assert "已经停用" in click(gw, card, "留着")["text"]
    rule(gw, "不要加粗")
    broke(gw, 3, rule_id=3)
    assert "不要了" in click(gw, evening(gw)["card"], "不要了")["text"] and [r["id"] for r in rules.current(memory.store)] == [2]


# ---------------- 没说“以后”的 ----------------
def ask(text="先给结论", occasion="所有回复", quote="先给结论行不行", same=None):
    return {"facts": [], "asks": [{"text": text, "occasion": occasion, "quote": quote, "same": same}]}


def test_said_twice_in_two_conversations_then_asked_once(tmp_path):
    router = Router(extract=[ask(), ask(quote="直接说结论", same="h1"), {"facts": []}, ask(quote="结论先说", same="h1"), {"facts": []}])
    gw, llm, memory, _, chans = gateway(tmp_path, ["好"] * 9, router)
    talk(gw, "先给结论行不行", "直接说结论", "嗯")
    assert not chans["fake"].cards and not rule_watch.waiting(memory.store, gw.clock)      # 同一段对话里说几次都只管这段
    assert len(router.calls["extract"]) == 3 and "h1: 先给结论" in str(router.calls["extract"][1])   # 搭在原来那次调用里，不多花一次
    talk(gw, rotate=True)
    talk(gw, "结论先说")
    assert len(rule_watch.waiting(memory.store, gw.clock)) == 1
    talk(gw, "继续")
    card = cards(chans)[-1]
    assert "以后都这样吗" in str(card) and "先给结论行不行" in str(card) and "结论先说" in str(card) and not rules.current(memory.store)
    n = len(chans["fake"].cards)
    talk(gw, "继续")
    assert len(chans["fake"].cards) == n                                       # 不答也不再问，留在记忆页上
    assert len(memory_view.overview(memory.store, tab="rules")["asks"]) == 1
    assert "记住了：先给结论" in click(gw, card, "以后都这样")["text"]
    r = rules.current(memory.store)[0]
    assert (r["text"], r["occasion"], r["quote"]) == ("先给结论", "reply", "结论先说")
    assert "已经处理过" in click(gw, card, "只是当时")["text"] and not rule_watch.waiting(memory.store, gw.clock)


def test_saying_no_means_it_is_never_asked_again(tmp_path):
    router = Router(extract=[ask(), ask(quote="结论先说", same="h1"), {"facts": []}, ask(quote="先说结论嘛", same="h1")])
    gw, _, memory, _, chans = gateway(tmp_path, ["好"] * 9, router)
    talk(gw, "先给结论行不行", rotate=True)
    talk(gw, "结论先说", "继续")
    assert "只算当时" in click(gw, cards(chans)[-1], "只是当时")["text"]
    talk(gw, rotate=True)
    n = len(chans["fake"].cards)
    talk(gw, "先说结论嘛", "继续")
    assert len(chans["fake"].cards) == n and not rules.current(memory.store) and not rule_watch.waiting(memory.store, gw.clock)


def test_made_up_or_misplaced_corrections_are_dropped(tmp_path):
    key = "sk-" + "a1B2" * 10
    bad = [{"text": "短一点", "occasion": "所有回复", "quote": "用户没说过的话"}, {"text": "短一点", "occasion": "写代码", "quote": "太长了"},
           {"text": "", "occasion": "所有回复", "quote": "太长了"}, {"text": f"用 {key}", "occasion": "所有回复", "quote": "太长了"},
           "不是字典", ]
    router = Router(extract=[{"facts": [{"text": "用户在学强化学习", "quote": "我在学强化学习"}], "asks": bad}, {"facts": [], "asks": "坏格式"},
                             {"facts": [], "asks": [{"quote": "太长了", "same": "h99"}, {"quote": "太长了", "same": "r99"}]}])
    gw, _, memory, *_ = gateway(tmp_path, ["好"] * 3, router)
    talk(gw, "太长了，我在学强化学习", "太长了", "太长了")
    assert not rule_watch.hints(memory.store, gw.clock) and len(memory.store.select(("fact",))) == 1     # 事实照存


def test_from_now_on_that_the_chat_model_missed_is_asked_right_away(tmp_path):
    said = "以后先给结论"
    gw, _, memory, _, chans = gateway(tmp_path, ["好的", "在"], Router(extract=[ask(quote=said)]))
    talk(gw, said, "在吗")
    assert "以后都这样吗" in str(cards(chans)[-1])
    add = {"tool_calls": [call("c1", "rule_add", text="先给结论", occasion="所有回复", quote=said)]}
    gw, _, memory, _, chans = gateway(tmp_path / "b", [add, "好的", "在"], Router(extract=[ask("回答先给结论", quote="先给结论，再举例")]))
    talk(gw, said + "，再举例")
    click(gw, cards(chans)[-1], "不用记")
    talk(gw, "在吗")
    assert "以后都这样吗" not in str(cards(chans)) and not rule_watch.hints(memory.store, gw.clock)    # 记过又被撤掉的，不再问


def test_nothing_is_asked_when_suggestions_are_off_or_another_flow_is_running(tmp_path):
    gw, _, memory, _, chans = gateway(tmp_path, ["好"] * 9, Router(extract=[ask(quote="以后先给结论")]))
    talk(gw, "以后先给结论")
    gw.cfg.suggestions = "off"
    talk(gw, "在吗")
    gw.cfg.suggestions = "on"
    flat, gw.ext.collect = gw.ext.collect, lambda event, *a, **kw: [{"what": "测验"}] if event == "occupied" else flat(event, *a, **kw)
    talk(gw, "在吗")
    assert not chans["fake"].cards and "/规则 记 1" in asyncio.run(gw.command("/规则"))
    gw.ext.collect = flat
    assert "记住了" in asyncio.run(gw.command("/规则 记 1")) and rules.current(memory.store)


def test_a_full_occasion_asks_which_to_swap(tmp_path):
    gw, _, memory, *_ = gateway(tmp_path, ["好"], Router(extract=[ask(quote="以后先给结论")]))
    for i in range(rules.MAX_PER_OCCASION):
        rule(gw, f"规矩 {i}")
    talk(gw, "以后先给结论")
    text, card = rule_watch.answer(memory.store, gw.clock, 1, True)
    assert "满了" in text and "换掉第 1 条" in str(card) and len(rules.current(memory.store)) == rules.MAX_PER_OCCASION


def test_scripts_without_a_watch_send_the_old_prompt(tmp_path):
    router = Router()
    gw, _, memory, clock, _ = gateway(tmp_path, [], router)
    how = dict(context=[], source={}, user_turns=[{"ts": clock.time(), "text": "太长了"}])
    asyncio.run(extract_facts(memory.llm, memory.store, memory.retriever, memory.embedder, clock, **how))
    system, user = router.calls["extract"][0]
    assert system["content"].startswith(EXTRACT_PROMPT[:40]) and "asks" not in system["content"] and "<corrections>" not in user["content"]


# ---------------- 搬旧的纠正 ----------------
LINE = "用户叫小林。偏好：写邮件时先写要求，再写原因（2026-10-08 告知）"


def old_corrections(gw):
    store = gw.memory.store
    store.set_block("user_profile", f"在读硕士\n{LINE}\n要求翻译时附上原文", actor="user")
    store.add("fact", "用户希望助手写邮件时先写要求，再写原因", vec=[1.0], source={"quote": "以后写邮件先写要求再写原因", "qv": 1})
    store.add("fact", "用户要求助手在 2026-12-20 提醒自己交表", vec=[1.0])
    store.add("fact", "用户说 Excel 不属于要复习的概念", vec=[1.0])
    return store


def plan(**rest):
    return {"rules": [{"text": "写邮件先写要求再写原因", "occasion": "办事", "from": [0, 3]}, {"text": "翻译附上原文", "occasion": "办事", "from": [1]},
                      {"text": "不推荐 Excel", "occasion": "复习推荐", "words": ["Excel", "pip"], "from": [2]},
                      {"text": "没有来源的", "occasion": "讲知识", "from": [99]}],
            "rest": {"0": "用户叫小林。", "1": "", "2": "", "3": "", **rest}}


def profile(store):
    return store.block("user_profile")["value"].splitlines()


def test_old_corrections_move_after_one_yes(tmp_path):
    router = Router(tidy=[plan()])
    gw, _, memory, _, chans = gateway(tmp_path, [], router)
    store = old_corrections(gw)
    out = asyncio.run(gw.command("/规则 整理"))
    asked = router.calls["tidy"][0][1]["content"]
    assert "提醒自己交表" not in asked and "在读硕士" not in asked and "找到 3 条" in out
    card = cards(chans)[-1]
    assert "画像去掉 1 行" in str(card) and "只留下“用户叫小林。”" in str(card) and "2 条事实停用" in str(card)
    assert not rules.current(store) and len(profile(store)) == 3                 # 点之前什么都没动
    assert "搬了 3 条规则" in click(gw, card, "全部搬过去")["text"]
    got = {r["text"]: r for r in rules.current(store)}
    assert got["写邮件先写要求再写原因"]["quote"] == "以后写邮件先写要求再写原因" and got["不推荐 Excel"]["words"] == ["Excel"]
    assert rules.heard(got["翻译附上原文"]).startswith("从旧记录搬来")                 # 不是原话就不说成原话
    assert profile(store) == ["在读硕士", "用户叫小林。"] and [m["text"] for m in store.select(("fact",))] == ["用户要求助手在 2026-12-20 提醒自己交表"]
    assert store.enable(1) and click(gw, card, "全部搬过去") is None               # 停用的能恢复；同一份清单只搬一次


def test_cards_of_a_command_go_back_to_where_it_was_typed(tmp_path):
    pc, phone = FakeChannel("pc"), FakeChannel("phone")
    gw, *_ = gateway(tmp_path, ["好"], Router(tidy=[plan()]), channels={"pc": pc, "phone": phone})
    old_corrections(gw)
    asyncio.run(say(gw, "在吗", "phone"))
    asyncio.run(say(gw, "/规则 整理", "pc"))
    assert "全部搬过去" in str(pc.cards) and not phone.cards


def test_a_profile_line_is_only_ever_cut_never_rewritten(tmp_path):
    assert rule_tidy.only_cut("用户叫小林。", LINE) and not rule_tidy.only_cut("用户姓林", LINE) and not rule_tidy.only_cut(LINE, LINE)
    assert not rule_tidy.only_cut("要客套", "先写要求，不要客套") and not rule_tidy.only_cut("再写原因，用户叫小林", LINE)      # 删一个字意思就反了
    gw, *_ = gateway(tmp_path, [], Router(tidy=[plan(**{"0": "用户的名字是小林", "1": None})]))
    store = old_corrections(gw)
    asyncio.run(gw.command("/规则 整理"))
    asyncio.run(gw.command("/规则 搬"))
    assert len(rules.current(store)) == 3 and profile(store) == ["在读硕士", LINE, "要求翻译时附上原文"]


def test_lines_the_code_reads_are_never_offered(tmp_path):
    gw, *_ = gateway(tmp_path)
    gw.memory.store.set_block("proactive_prefs", "关注主题：喜欢的方向 A\n屏蔽主题：不要八卦\n早报偏好：不要太长\n计划拖了不要反问，直接给缩短的版本", actor="user")
    assert [s["text"] for s in rule_tidy.sources(gw.memory.store)] == ["计划拖了不要反问，直接给缩短的版本"]


def test_moving_some_leaves_the_rest_alone(tmp_path):
    two = {"rules": [{"text": "先写要求", "occasion": "办事", "from": [0]}, {"text": "再写原因", "occasion": "办事", "from": [0, 3]}], "rest": {"0": "用户叫小林。", "3": ""}}
    gw, *_ = gateway(tmp_path, [], Router(tidy=[two, two]))
    store = old_corrections(gw)
    run = lambda text: asyncio.run(gw.command(text))
    run("/规则 整理")
    assert "只有 1 到 2" in run("/规则 搬 7") and "搬了 1 条规则" in run("/规则 搬 2")
    assert [r["text"] for r in rules.current(store)] == ["再写原因"] and LINE in profile(store)      # 这一行里还有一条没搬，先留着
    assert "没有待搬的清单" in run("/规则 搬")
    run("/规则 整理")
    store.set_block("user_profile", "用户改过了", actor="user")
    assert "先不搬" in run("/规则 不搬") and rule_tidy.pending(store) is None
    assert profile(store) == ["用户改过了"]


def test_a_rule_that_cannot_move_keeps_its_old_record(tmp_path):
    router = Router(tidy=[plan()])
    gw, *_ = gateway(tmp_path, [], router)
    store = old_corrections(gw)
    asyncio.run(gw.command("/规则 整理"))
    for i in range(rules.MAX_PER_OCCASION):
        rule(gw, f"规矩 {i}", "办事")
    out = asyncio.run(gw.command("/规则 搬"))
    assert "没搬成" in out and "满了" in out and LINE in profile(store) and [r["text"] for r in rules.current(store, "review")] == ["不推荐 Excel"]


def test_an_existing_rule_only_retires_the_copies(tmp_path):
    gw, *_ = gateway(tmp_path, [], Router(tidy=[{"rules": [{"rule": 1, "from": [3]}, {"rule": 9, "from": [0]}], "rest": {"3": ""}}]))
    store = old_corrections(gw)
    rule(gw, "先写要求", "办事")
    asyncio.run(gw.command("/规则 整理"))
    assert "停用了 1 条重复的事实" in asyncio.run(gw.command("/规则 搬")) and len(rules.current(store)) == 1
    empty, *_ = gateway(tmp_path / "b")
    assert "没有找到" in asyncio.run(empty.command("/规则 整理"))


# ---------------- 评测脚本：用假模型走一遍，别等花钱时才发现跑不通 ----------------
def test_the_watch_evaluation_runs_offline(tmp_path):
    from eval import rules as ev
    replies = {"太长了，捡重点说就行": {"text": "只说重点", "occasion": "所有回复", "quote": "太长了"}, "能不能先说结论": {"quote": "先说结论", "same": "h1"},
               "怎么又画了个表格": {"quote": "怎么又画了个表格", "same": "r1"}, "把上面那段话改短一点，发给老师用": {"text": "写短一点", "occasion": "所有回复", "quote": "改短一点"}}

    def bg(messages):
        text = messages[-1]["content"]
        if "<old>" in text:
            return plan(**{"0": "用户叫小林。"}) | {"rules": [{"text": "写邮件先写要求再写原因", "occasion": "办事", "from": [0, 2]}]}
        got = next((a for k, a in replies.items() if k in text), None)
        return {"facts": [], "asks": [got] if got else []}
    main = FakeLLM(script=lambda messages: missed("怎么又用表格"))
    saved = []
    rows = asyncio.run(ev.run_all(ev.watch_jobs(main, FakeLLM(completions=lambda m: json.dumps(bg(m), ensure_ascii=False)), tmp_path), done={}, save=saved.append))
    by = {r["id"]: r for r in rows}
    assert len(rows) == len(saved) == 10 and not [r for r in rows if "error" in r]
    assert all(by[k]["watch"] for k in ("ask-new", "ask-again", "ask-missed", "no-content", "tidy", "missed"))
    assert not by["no-edit"]["watch"] and not by["ask-new-fact"]["watch"]        # 模型认错、漏认都算错
    assert "8/10" in ev.report_watch(rows)


# ---------------- 记忆页 ----------------
def test_the_rules_tab_and_its_buttons(tmp_path):
    gw, _, memory, _, chans = gateway(tmp_path, [], Router(tidy=[plan()]))
    store = old_corrections(gw)
    rule(gw), rule(gw, "不推荐 pip", "复习推荐", words="pip")
    broke(gw, 1)

    def press(action, mid=None, **kw):
        return asyncio.run(gw.page("memory_action")({"type": "memory_action", "action": action, "id": mid, "tab": "rules", **kw}))
    page = memory_view.overview(store, tab="rules")
    a, b = page["items"]
    assert page["counts"]["rules"] == 2 and "又犯了 1 次" in a["tally"] and a["by_code"] and a["source"] == "你说的是：“以后别用表格”"
    assert set(a["moves"]) == {"explain", "task", "notes", "brief", "ledger"} - ({"ledger"} - set(rules.OCCASIONS)) and set(b["moves"]) == {"brief"}
    assert [x["id"] for x in memory_view.overview(store, tab="rules", q="pip")["items"]] == [2]
    assert press("rule_move", 1, arg="讲知识")["items"][0]["occasion"] == "explain"
    assert [x["id"] for x in press("rule_off", 1)["items"]] == [2]
    assert press("rule_on", 1, show="disabled")["items"] == []
    found = press("rule_find")
    assert "找到 3 条" in found["text"] and len(found["tidy"]["rules"]) == 3 and not chans["fake"].cards      # 清单画在页面上，不往对话里发
    assert "搬了 1 条" in press("rule_bring", only=[2])["text"] and store.kv_get("rule_tidy") is None
