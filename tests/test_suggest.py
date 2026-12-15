"""D70 ⑧：顺带建议。时机由代码定；节流；按钮只能触发三种命令；出错不影响对话。"""
import asyncio

from helpers import call, make_gateway, say
from myagent.personal import suggest


def _seed_spot(store, now, title="RAG", last_review_days=30):
    with store.db:
        store.db.execute("INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, importance)"
                         " VALUES ('s1', ?, 'Spots/RAG.md', 1, 2.0, ?, ?, 1.0)",
                         (title, now - last_review_days * 86400, now + 86400))


def _buttons(card):
    return [b for el in card["elements"] if el.get("tag") == "action" for b in el["actions"]]


def test_quiz_suggestion_when_mentioned_spot_is_fading(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, ["检索增强生成就是……", "好", "好"])
    _seed_spot(memory.store, clock.time())
    asyncio.run(say(gw, "RAG 的检索步骤是什么来着"))
    cards = chans["fake"].cards
    assert len(cards) == 1 and "「RAG」" in cards[0]["elements"][0]["content"]
    accept = _buttons(cards[0])[0]["value"]
    assert accept["command"] == "/测验 RAG" and accept["channel"] == "fake"
    assert chans["fake"].replies[0] == "检索增强生成就是……"                        # 回复先发，卡片在后
    asyncio.run(say(gw, "RAG 还有什么变体"))
    assert len(chans["fake"].cards) == 1                                           # 同一件事冷却期内不重复
    assert gw.on_card_action(accept) == {"suggestion": "accepted", "command": "/测验 RAG"}
    assert gw.inbox.get_nowait().text == "/测验 RAG"


def test_no_suggestion_when_fresh_off_or_busy(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, ["好"] * 3)
    _seed_spot(memory.store, clock.time(), last_review_days=0)                     # 刚复习过
    asyncio.run(say(gw, "RAG 怎么做"))
    assert chans["fake"].cards == []
    (tmp_path / "off").mkdir()
    off, _, m2, c2, ch2 = make_gateway(tmp_path / "off", ["好"], modules={"ledger"})
    _seed_spot(m2.store, c2.time())
    asyncio.run(say(off, "RAG 怎么做"))
    assert ch2["fake"].cards == []                                                 # 学习模块没开
    memory.store.kv_set("active_quiz", {"spot": "x"})
    assert suggest.pick(memory.store, clock, text="RAG", new_events=[], space="study") is None   # 测验进行中不打断


def test_review_suggestion_after_task_done_and_spot_candidate(tmp_path):
    script = [{"tool_calls": [call("c1", "task_update", task_id="p1", action="done")]}, "恭喜完成", "好"]
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script)
    now = clock.time()
    with memory.store.db:
        memory.store.db.execute("INSERT INTO tasks(id, kind, space, goal, status, created_at, updated_at)"
                                " VALUES ('p1', 'path', 'study', '学会 RAG', 'active', ?, ?)", (now, now))
    asyncio.run(say(gw, "学习路径 p1 我学完了"))
    assert _buttons(chans["fake"].cards[0])[0]["value"]["command"] == "/复盘 学会 RAG"
    memory.store.kv_set("pending_spot_candidates", ["向量数据库"])
    asyncio.run(say(gw, "今天又在看向量数据库"))
    assert _buttons(chans["fake"].cards[1])[0]["value"]["command"] == "/沉淀 向量数据库"


def test_daily_cap_dismiss_and_command_whitelist(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [])
    store = memory.store
    for i in range(suggest.DAILY_CAP):
        suggest.mark_shown(store, clock, f"k{i}")
    store.kv_set("pending_spot_candidates", ["向量数据库"])
    assert suggest.pick(store, clock, text="向量数据库", new_events=[], space="study") is None
    clock.advance(days=1)
    s = suggest.pick(store, clock, text="向量数据库", new_events=[], space="study")
    assert s and s["command"] == "/沉淀 向量数据库"
    value = _buttons(suggest.card(s, "fake"))[1]["value"]
    assert gw.on_card_action(value) == {"suggestion": "dismissed"}
    assert suggest.pick(store, clock, text="向量数据库", new_events=[], space="study") is None
    evil = {"kind": "suggestion", "action": "accept", "key": "x", "command": "/memory forget 1", "channel": "fake"}
    assert gw.on_card_action(evil) is None and gw.inbox.empty()


def test_suggestion_failure_does_not_break_reply(tmp_path, monkeypatch):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, ["正常回复"])
    monkeypatch.setattr(suggest, "pick", lambda *a, **k: 1 / 0)
    asyncio.run(say(gw, "RAG"))
    assert chans["fake"].replies == ["正常回复"]
