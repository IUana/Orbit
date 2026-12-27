"""D88：召回只带明显相关的，一次性的事过期让位，记账不带长期记忆。"""
import asyncio
from datetime import datetime, timedelta

import pytest

from helpers import Router, call, make_gateway, make_memory, say
from myagent.extensions.life.ledger import is_entry
from myagent.personal.memory.expiry import sweep, until_of
from myagent.personal.memory.facts import extract_facts
from myagent.personal.modules import MODULES


def add(memory, text, kind="fact", **kw):
    async def run():
        return memory.store.add(kind, text, vec=(await memory.embedder.embed([text]))[0], **kw)
    return asyncio.run(run())


def fillers(memory, n=40):
    for i in range(n):
        add(memory, f"第{i}天散步路过公园门口第{i}棵树", importance=5)


def recalled(memory, text):
    memory.by_side = True
    asyncio.run(memory.recall(text))
    return [h["text"] for h in memory.store.recalls(1)[0]["results"]]


def test_being_recalled_does_not_make_a_memory_rank_higher(tmp_path):
    memory, clock = make_memory(tmp_path)
    ids = [add(memory, t) for t in ("用户在写论文实验部分", "用户在改论文实验图表")]
    ask = lambda: {h.id: h.parts["recency"] for h in asyncio.run(memory.retriever.search("论文实验", k=2))}
    clock.advance(hours=24 * 30)
    first = ask()
    for _ in range(5):                                          # 例行检查每 30 分钟召回一次，不能替它们续期
        asyncio.run(memory.retriever.search("论文实验图表", k=1))
    assert ask() == first and all(abs(first[i] - 0.5) < 0.01 for i in ids), "新近度看事情发生多久了，30 天减半"
    late = add(memory, "用户上个月交过论文实验初稿", valid_from=clock.time() - 60 * 86400)      # 今天才整理出来的旧事
    assert abs(next(h.parts["recency"] for h in asyncio.run(memory.retriever.search("论文实验初稿", k=3)) if h.id == late) - 0.25) < 0.01


def test_important_but_unrelated_does_not_take_the_slot(tmp_path):
    memory, _ = make_memory(tmp_path)
    fillers(memory)
    add(memory, "用户平时用 venv 管理 Python 环境", importance=4)
    add(memory, "他挑餐馆看店员记不记得熟客", kind="reflection", importance=10)
    got = recalled(memory, "Python 环境用什么管理")
    assert got[0] == "用户平时用 venv 管理 Python 环境"
    assert not any("熟客" in t for t in got), "归纳几乎都是 8–10 分，不能靠分高每句话都跟着来"


def test_relevance_outweighs_importance(tmp_path):
    memory, _ = make_memory(tmp_path)
    add(memory, "用户平时用 venv 管理 Python 环境", importance=3)
    add(memory, "用户觉得 Python 环境出毛病最耽误周末", kind="reflection", importance=10)       # 沾一点边、分很高
    add(memory, "路过公园门口", importance=5)
    hits = asyncio.run(memory.retriever.search("Python 环境用什么管理", k=3))
    rel = {h.text: h.parts["relevance"] for h in hits}
    assert 0.1 < rel["用户觉得 Python 环境出毛病最耽误周末"] / rel["用户平时用 venv 管理 Python 环境"] < 0.9
    assert hits[0].text == "用户平时用 venv 管理 Python 环境"


def test_only_clearly_relevant_ones_are_brought_and_slots_stay_empty(tmp_path):
    memory, _ = make_memory(tmp_path)
    few = ["用户养了一只猫", "用户住在三楼", "用户平时用 venv 管理 Python 环境"]
    for t in few:
        add(memory, t)
    assert len(recalled(memory, "Python 环境用什么管理")) == 3, "记忆还少的时候不设这道门槛：平均值不准，宁可多带"
    fillers(memory)
    got = recalled(memory, "Python 环境用什么管理")
    assert got[0] == "用户平时用 venv 管理 Python 环境" and len(got) <= 2, "名额有 8 个，没有相关的就空着"


def test_sharing_a_common_word_is_not_enough(tmp_path):
    memory, _ = make_memory(tmp_path)
    for i in range(40):
        add(memory, f"公园管理处门口第{i}棵树第{i}天开花路过散步拍照")
    add(memory, "用户平时用 venv 管理 Python 环境")
    got = recalled(memory, "Python 环境用什么管理")
    assert got[0] == "用户平时用 venv 管理 Python 环境" and len(got) <= 2, "40 条都有“管理”两个字，不能因为撞上一个词就全带上"


def test_until_is_checked_against_the_text_and_the_day_it_was_said():
    text = "用户要求助手在 2026-12-24 提醒自己改简历"
    assert until_of("2026-12-24", text, "2026-12-23") == "2026-12-24"
    assert until_of("2026-12-25", text, "2026-12-23") is None, "日期不在这句话里"
    assert until_of("2026-01-08", "2026-01-08 提醒用户去办健身卡", "2026-12-17") is None, "年份写错的当长期留着，不能一存进来就过期"
    assert [until_of(v, text, "2026-12-23") for v in (None, "", "明天", "20261224", 3)] == [None] * 5


def run_extract(memory, text):
    asyncio.run(extract_facts(memory.llm, memory.store, memory.retriever, memory.embedder, memory.clock, context=[], source={},
                              user_turns=[{"ts": memory.clock.time(), "text": text}]))


def test_one_off_facts_expire_a_week_later_and_lasting_ones_stay(tmp_path):
    router = Router(extract=[{"facts": [{"text": "用户要求助手在 2026-10-27 提醒自己交房租", "until": "2026-10-27"},
                                        {"text": "用户邻居的生日是 12 月 19 日", "until": None}]}])
    memory, clock = make_memory(tmp_path, router)
    run_extract(memory, "27 号提醒我交房租；邻居生日是 12 月 19 日")
    texts = lambda: [m["text"] for m in memory.store.select(("fact",))]
    clock.set(datetime(2026, 11, 3, 23, 0))
    asyncio.run(memory.recall("房租"))
    assert len(texts()) == 2, "过了那天再留一周：用户会问错过了什么提醒"
    clock.set(datetime(2026, 11, 4, 0, 30))
    block = asyncio.run(memory.recall("房租"))
    assert texts() == ["用户邻居的生日是 12 月 19 日"] and "房租" not in block
    ev = memory.store.events()[0]
    assert (ev["op"], ev["actor"]) == ("EXPIRE", "expiry") and "2026-10-27" in ev["reason"]
    # 用户恢复 = 要留着，第二天也不能再停掉
    assert memory.store.enable(ev["memory_id"])
    clock.advance(hours=24)
    asyncio.run(memory.recall("房租"))
    assert len(texts()) == 2


def test_merging_into_a_lasting_fact_does_not_make_it_expire(tmp_path):
    merged = "用户邻居的生日是 12 月 19 日，要在 2026-12-19 提醒自己"
    router = Router(extract=[{"facts": [{"text": "用户邻居的生日是 12 月 19 日"}]},
                             {"facts": [{"text": "用户要在 2026-12-19 提醒自己邻居生日", "until": "2026-12-19"}]}],
                    update=[{"ops": [{"fact": 0, "op": "UPDATE", "target": 0, "text": merged}]}])
    memory, _ = make_memory(tmp_path, router)
    run_extract(memory, "邻居生日是 12 月 19 日")
    run_extract(memory, "12 月 19 日提醒我邻居生日")
    assert [(m["text"], m["source"].get("until")) for m in memory.store.select(("fact",))] == [(merged, None)]


def test_rescheduled_one_off_moves_its_day(tmp_path):
    router = Router(extract=[{"facts": [{"text": "用户要在 2026-11-02 提醒自己续签签证", "until": "2026-11-02"}]},
                             {"facts": [{"text": "用户续签签证的提醒改到 2026-11-09", "until": "2026-11-09"}]}],
                    update=[{"ops": [{"fact": 0, "op": "UPDATE", "target": 0, "text": "用户要在 2026-11-09 提醒自己续签签证"}]}])
    memory, _ = make_memory(tmp_path, router)
    run_extract(memory, "11 月 2 日提醒我续签签证")
    run_extract(memory, "签证提醒改到 11 月 9 日")
    assert [m["source"]["until"] for m in memory.store.select(("fact",))] == ["2026-11-09"]


def test_old_reminder_facts_are_marked_once_and_lasting_details_are_kept(tmp_path):
    memory, clock = make_memory(tmp_path, start=datetime(2026, 12, 2, 10, 0))
    gone = add(memory, "用户要求助手在 2026-12-04 提醒自己给阳台换灯泡。")
    kept = [add(memory, t) for t in (
        "用户邻居的生日是 12 月 19 日，用户要求助手在 2026-12-03 16:30 提醒自己。",
        "用户要求助手在 2026-12-04 提醒自己邻居的生日是 12 月 19 日。",
        "用户要求助手每天早上7点提醒用户给绿萝浇水。",
        "用户要求助手在 2026-01-08 提醒自己去办健身卡。",         # 年份抽错了，其实是明年
        "用户需在 2026-12-03 的合唱排练上领唱。")]
    clock.advance(hours=24 * 20)
    assert sweep(memory.store, clock) == 1
    assert memory.store.get(gone)["valid_to"] and sorted(m["id"] for m in memory.store.select(("fact",))) == kept
    late = add(memory, "用户要求助手在 2026-12-22 提醒自己交报告。")     # 认旧的只有第一次；新的由抽取给 until
    clock.advance(hours=24 * 30)
    assert sweep(memory.store, clock) == 0 and memory.store.get(late)["valid_to"] is None


def test_expiry_problem_does_not_break_the_conversation(tmp_path, monkeypatch):
    memory, _ = make_memory(tmp_path)
    monkeypatch.setattr("myagent.personal.memory.manager.sweep", lambda *a: 1 / 0)
    assert asyncio.run(memory.recall("你好")).startswith("<context now=")


@pytest.mark.parametrize("text, plain", [
    ("记账 20 中饭", True), ("记帐 8 中饭", True), ("记账 11.5 中饭，18.2 晚饭", True), ("记账买伞60元，修车25.5元", True), ("记一笔账 20 打车", True),
    ("我这个月记了多少账？", False), ("记账 45 买课本，归到学习", False), ("记账 30 礼物，邻居生日是哪天", False), ("记账", False),
    ("明天提醒我记账 20", False), ("记账 5 早饭\n再帮我看看 Redis 学到哪了", False), ("用户 20 中饭", False)])
def test_what_counts_as_just_an_entry(text, plain):
    assert is_entry(text) is plain


def test_ledger_entries_do_not_carry_memories(tmp_path):
    entry = [{"tool_calls": [call("c1", "ledger_add", amount=20, note="中饭")]}, "记好了", "你爱吃面"]
    gw, llm, memory, *_ = make_gateway(tmp_path, entry)
    add(memory, "用户中饭常吃面", space="life")
    asyncio.run(say(gw, "记账 20 中饭"))
    assert memory.store.recalls(5) == [] and "常吃面" not in str(llm.seen[0]["messages"] if isinstance(llm.seen[0], dict) else llm.seen[0])
    asyncio.run(say(gw, "我中饭常吃什么"))
    assert [h["text"] for h in memory.store.recalls(1)[0]["results"]] == ["用户中饭常吃面"]


def test_entries_are_ordinary_messages_when_ledger_is_off(tmp_path):
    gw, _, memory, *_ = make_gateway(tmp_path, ["好的"], modules=set(MODULES) - {"ledger"})
    add(memory, "用户中饭常吃面", space="life")
    asyncio.run(say(gw, "记账 20 中饭"))
    assert len(memory.store.recalls(5)) == 1
