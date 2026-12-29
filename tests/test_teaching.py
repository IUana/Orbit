"""D96：哪种讲法对哪个知识点有用。只记用户的原话，光说“懂了”不记，满 3 个知识点问一次要不要变成规则。全部离线。"""
import asyncio
import json
from datetime import datetime

import pytest

from helpers import Router, call, make_gateway, make_memory, say
from myagent.extensions.learning import placeholders, quiz, teaching
from myagent.extensions.learning.spots import recall_spots_block
from myagent.personal import rules
from myagent.tools import ToolError

START = datetime(2026, 12, 23, 10, 0)


@pytest.mark.parametrize("way,said,quote", [
    ("example", "哦，这个例子好懂多了，继续", "这个例子好懂多了"), ("picture", "画成图就清楚了", "画成图就清楚了"),
    ("analogy", "用停车位打比方我一下就明白了", "用停车位打比方我一下就明白了"), ("steps", "这么讲我就懂了", "这么讲我就懂了"),
    ("numbers", "代入数字算一遍就理解了，谢谢", "代入数字算一遍就理解了"), ("画图", "公式还是没懂，不过图我看懂了", "图我看懂了"),
])
def test_helped_needs_the_reason_in_their_words(way, said, quote):
    assert teaching.check(way, "helped", quote, said)[1] is True


@pytest.mark.parametrize("way,said,quote", [
    ("example", "懂了", "懂了"), ("example", "明白了，谢谢", "明白了"), ("example", "原来如此，清楚了", "清楚了"),      # 没说是什么起的作用
    ("picture", "这个例子好懂", "这个例子好懂"),                                                        # 说的是例子，不是图
    ("example", "这个例子没看懂", "例子没看懂"), ("example", "这个例子没看懂", "看懂"),                       # 摘一半，意思反了
    ("example", "再举个例子吧", "再举个例子吧"), ("example", "这个例子好懂", "例子非常好"),                     # 没说懂；不是原话
    ("magic", "这个例子好懂", "这个例子好懂"),
])
def test_helped_is_refused_otherwise(way, said, quote):
    with pytest.raises(ToolError):
        teaching.check(way, "helped", quote, said)


def test_not_helped_needs_them_to_say_so():
    for said in ("还是没懂", "听不懂", "越说越糊涂了", "太抽象了", "不太明白", "没看懂这一段", "这个比方没用"):
        assert teaching.check("analogy", "not_helped", said, said) == ("analogy", False)
    for said in ("继续", "没问题", "不难理解", "懂了", "那哈希表呢"):
        with pytest.raises(ToolError, match="没说没懂"):
            teaching.check("analogy", "not_helped", said, said)


def _spots(store, clock, *names):
    return [placeholders.ensure(store, clock, n) for n in names]


def test_recall_brings_the_latest_word_on_each_way(tmp_path):
    memory, clock = make_memory(tmp_path, None, start=START)
    store = memory.store
    a, b = _spots(store, clock, "哈希表", "跳表")
    put = lambda sid, way, helped, quote, **kw: (clock.advance(minutes=1), teaching.add(store, clock, spot_id=sid, way=way, helped=helped, quote=quote, **kw))[1]
    put(a, "analogy", False, "这个比方没听懂", detail="把桶比作抽屉")
    put(a, "picture", True, "画成图就懂了", session="s.jsonl", at=7)
    put(a, "steps", False, "还是没懂")
    put(a, "steps", True, "一步步来就明白了")                                     # 同一种讲法以最近一次为准
    assert put(a, "steps", True, "一步步来，就明白了")["id"] == 4 and len(teaching.of_spot(store, a)) == 4      # 同一句话不重复记
    block = recall_spots_block(store, clock, "再讲讲哈希表")
    assert "先用这种讲法：「画图」，用户说“画成图就懂了”" in block and "先用这种讲法：「一步步拆开」" in block
    assert "避开这种讲法：「打比方」（把桶比作抽屉）" in block and "避开这种讲法：「一步步拆开」" not in block
    assert "讲法" not in recall_spots_block(store, clock, "再讲讲跳表")               # 只管各自的知识点
    # 用户彻底删除过那句话：哪里都不再拿出来
    gone = lambda session: [(5, 9)] if session == "s.jsonl" else []
    assert "画图" not in recall_spots_block(store, clock, "再讲讲哈希表", unlisted=gone) and "画图" not in teaching.show(store, clock, gone)
    level = store.db.execute("SELECT level, last_review FROM spots WHERE id = ?", (a,)).fetchone()
    assert tuple(level) == (0, None) and not store.db.execute("SELECT COUNT(*) FROM mastery_events").fetchone()[0]    # 不是掌握度证据
    assert "删掉了第 2 条" in teaching.update(store, clock, "#2", "remove") and "画图" not in recall_spots_block(store, clock, "再讲讲哈希表")
    assert "恢复了第 2 条" in teaching.update(store, clock, 2, "restore") and "画图" in recall_spots_block(store, clock, "再讲讲哈希表")
    with pytest.raises(ToolError):
        teaching.update(store, clock, 99, "remove")


def test_three_spots_ask_once_and_only_a_click_makes_a_rule(tmp_path):
    memory, clock = make_memory(tmp_path, None, start=START)
    store = memory.store
    a, b, c, d = _spots(store, clock, "哈希表", "跳表", "堆", "图遍历")
    none = lambda session: []
    good = lambda sid, quote="这个例子好懂": (clock.advance(minutes=1), teaching.add(store, clock, spot_id=sid, way="example", helped=True, quote=quote))
    good(a), good(a, "例子讲得明白"), good(b)
    assert teaching.promote(store, "example", none) is None                       # 两个知识点，同一个说两次不算两个
    clock.advance(minutes=1)
    teaching.add(store, clock, spot_id=b, way="example", helped=False, quote="这个例子没懂")
    good(c)
    assert teaching.promote(store, "example", none) is None                       # 后来又说没懂的不算
    good(d)
    card, text = teaching.promote(store, "example", none)
    assert "这 3 个知识点你都说「举例子」管用" in text and "堆" in text and rules.current(store) == []
    assert teaching.promote(store, "example", none) is None                       # 只问一次
    assert "讲知识时先举例子" in teaching.rule_from(store, clock, "example")[0]
    r = rules.current(store, "explain")[0]
    assert r["quote"] == "这个例子好懂"
    # 已经有这样的规则：不用再问
    store.kv_set(teaching.ASKED, [])
    assert teaching.promote(store, "example", none) is None


def test_in_a_real_turn(tmp_path):
    """讲了 → 说没懂 → 记下并换讲法；记的东西下次带上；第一次来问的“不懂”、测验里的“不会”都不记。"""
    async def scenario():
        note = lambda i, outcome, quote, way="analogy", **kw: {"tool_calls": [
            call(f"n{i}", "teach_note", concept="哈希表", way=way, outcome=outcome, quote=quote, **kw)]}
        script = [note(0, "not_helped", "我不懂哈希表"), "哈希表就像一排抽屉……",
                  note(1, "not_helped", "没听懂", detail="一排抽屉"), "上次的比方没讲清，这次画成图：……",
                  note(2, "helped", "懂了", way="picture"), "好的，继续。",
                  note(3, "helped", "画成图我就明白了", way="picture"), "好的。",
                  "这次还是画图讲……", note(4, "not_helped", "不太懂，不会"), "先记下来。"]
        gw, llm, memory, clock, channels = make_gateway(tmp_path, script, Router(), start=START)
        store = memory.store
        _spots(store, clock, "哈希表")
        rows = lambda: [(r["way"], r["helped"], r["quote"], r["detail"]) for r in teaching._rows(store)]
        last = lambda: [e["message"]["content"] for e in gw.main_agent().session.events if e["type"] == "message" and e["message"]["role"] == "tool"][-1]
        await say(gw, "我不懂哈希表，讲讲")
        assert rows() == [] and "还没讲过" in last()
        await say(gw, "没听懂")
        assert rows() == [("analogy", 0, "没听懂", "一排抽屉")] and "别再用「打比方」" in last() and "半句" in last()
        await say(gw, "懂了")
        assert len(rows()) == 1 and "不记" in last()
        await say(gw, "画成图我就明白了")
        assert rows()[0][:3] == ("picture", 1, "画成图我就明白了")
        await say(gw, "明天再讲一遍哈希表")
        sent = json.dumps(llm.seen[-1], ensure_ascii=False)
        assert "先用这种讲法：「画图」" in sent and "避开这种讲法：「打比方」" in sent
        # 答测验题时说的“不会”不是讲法没用
        quiz.begin(store, clock, "哈希表", session_name=gw.main_agent().session.path.name)
        quiz.next_item(store, clock, event_index=len(gw.main_agent().session.events), session_name=gw.main_agent().session.path.name)
        await say(gw, "不太懂，不会")
        assert len(rows()) == 2 and "答测验题" in last()
        quiz.cancel(store)
        # 页面上删掉，等同 /讲法 删
        spot = store.db.execute("SELECT id FROM spots").fetchone()[0]
        page = gw.ext.request("profile_spot")({"id": spot})
        assert [t["way"] for t in page["teaching"]] == ["画图", "打比方"] and page["teaching"][1]["detail"] == "一排抽屉"
        page = await gw.ext.request("teaching_update")({"id": 1, "spot": spot, "action": "remove"})
        assert [t["way"] for t in page["teaching"]] == ["画图"]
        assert "画图管用" in await gw.command("/讲法") and "恢复了" in await gw.command("/讲法 恢复 1")
    asyncio.run(scenario())


def test_unknown_concepts_and_secrets_are_not_stored(tmp_path):
    async def scenario():
        script = ["讲过了……", {"tool_calls": [call("n1", "teach_note", concept="量子纠缠", way="analogy", outcome="not_helped", quote="没听懂")]}, "换个说法。"]
        gw, *_ = make_gateway(tmp_path, script, Router(), start=START)
        await say(gw, "讲讲量子纠缠")
        await say(gw, "没听懂")
        assert teaching._rows(gw.memory.store) == []
        sid, = _spots(gw.memory.store, gw.clock, "哈希表")
        with pytest.raises(ToolError, match="不能写进记忆"):
            teaching.add(gw.memory.store, gw.clock, spot_id=sid, way="code", helped=True, quote="代码 sk-abcdefghijklmnopqrstuvwxyz123456 看懂了")
    asyncio.run(scenario())


def test_the_card_follows_the_reply_and_a_click_makes_the_rule(tmp_path):
    async def scenario():
        script = [{"tool_calls": [call("n1", "teach_note", concept="堆", way="example", outcome="helped", quote="这个例子好懂")]}, "好的。"]
        gw, _, memory, clock, channels = make_gateway(tmp_path, script, Router(), start=START)
        store = memory.store
        for sid in _spots(store, clock, "哈希表", "跳表", "堆")[:2]:
            teaching.add(store, clock, spot_id=sid, way="example", helped=True, quote="例子讲得明白")
        await say(gw, "这个例子好懂")
        value = channels["fake"].cards[-1]["elements"][-1]["actions"][0]["value"]
        assert value["kind"] == "teaching_rule" and "记住了" in gw.on_card_action(value, "fake")["text"]
        assert "讲知识时先举例子" in gw.system_prompt()
        assert "只留在" in gw.on_card_action({**value, "action": "no"}, "fake")["text"]
    asyncio.run(scenario())
