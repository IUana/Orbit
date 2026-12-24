"""D81 J5 对账、成绩、放权：预测到期晚间问、只由用户标、重判作废旧的、样本不够不给比例、变差自动收回。"""
import asyncio
import json

import pytest

from helpers import call, say
from myagent.personal import judgment_record as rec
from myagent.personal import judgments as jm
from myagent.personal.autonomy import builtin_level
from myagent.personal.memory import decisions as dec
from myagent.personal.memory.export import export_memories
from myagent.tools import ToolError
from test_judgments import ASK, FIRST, PROPOSE, body, card_value, judged, met, settle, setup

TEXT = "两周后还没有跑通一次训练"


def ask(gw, type_, **kw):
    return gw.judgments_request({"type": type_, "req": 7, **kw})


def packet(question="要不要做？", category="research"):
    return {"question": question, "action": "做这件事", "category": category, "facts": PROPOSE["facts"],
            "criteria": [{"text": "资源", "top": False}]}


def store_with(tmp_path, topics=0, per=2, category="research"):
    """topics 件事，每件 per 条预测，全部到期。"""
    tmp_path.mkdir(exist_ok=True)
    gw, _, memory, clock, ch, _ = setup(tmp_path, [], [])
    for i in range(topics):
        p = packet(f"第 {i} 件事要不要做？", category)
        b = jm.validate(body(criteria=[{"id": "C1", "finding": "bad", "why": "", "refs": ["F1"]}],
                             predictions=[{"text": f"第 {i} 件事的预测 {k}", "days": 1} for k in range(per)]), p)
        jm.save_new(memory.store, clock, p, b, None)
    clock.advance(days=1)
    return gw, memory.store, clock, ch


def mark_all(store, clock, results):
    for r, res in zip(rec.due(store, clock), results):
        clock.advance(seconds=1)
        out = rec.mark(store, clock, r["id"], res)
    return out


def test_due_prediction_is_asked_in_the_evening_and_marked(tmp_path):
    """验收：一条到期预测在晚间被问到并标上结果。"""
    gw, _, memory, clock, ch, _ = setup(tmp_path, FIRST, [body()])
    asyncio.run(judged(gw, ch))
    store = memory.store
    assert rec.due(store, clock) == [] and "预测" not in asyncio.run(gw.run_evening_checkin(deliver=False))["text"]
    pid = store.db.execute("SELECT id FROM judgment_predictions").fetchone()["id"]
    with pytest.raises(ToolError, match="才到期"):
        rec.mark(store, clock, pid, "对")
    clock.advance(days=14)
    preview = asyncio.run(gw.run_evening_checkin(deliver=False))["text"]
    assert TEXT in preview and f"/判断 mark {pid} 对" in preview and "照着做了才成立" in preview
    assert store.db.execute("SELECT asked FROM judgment_predictions").fetchone()["asked"] == 0      # 只是预览，不算问过
    assert asyncio.run(gw.run_evening_checkin(deliver=True))
    assert store.db.execute("SELECT asked FROM judgment_predictions").fetchone()["asked"] == 1
    out = asyncio.run(gw.command(f"/判断 mark {pid} 错"))
    assert "已标「错」" in out and rec.due(store, clock) == []
    assert "错 1 条" in asyncio.run(gw.command("/判断 成绩")) and "你标的：错" in asyncio.run(gw.command("/判断 show 1"))
    asyncio.run(gw.command(f"/判断 mark {pid} 对"))                   # 标错了可以重标
    assert rec.record(store, clock)[0]["right"] == 1


def test_an_ignored_prediction_is_asked_three_evenings_then_left_on_the_page(tmp_path):
    gw, store, clock, _ = store_with(tmp_path, topics=2)
    for _ in range(rec.ASK_TIMES):
        items = rec.evening_items(store, clock)
        assert len(items["predictions"]) == rec.MAX_ASK
        rec.mark_asked(store, items)
    assert len(rec.evening_items(store, clock)["predictions"]) == 1 and len(ask(gw, "judgments_overview")["due"]) == 4


def test_questions_are_not_accepted_as_predictions():
    p = packet()
    ok = [{"id": "C1", "finding": "bad", "why": "", "refs": ["F1"]}]
    with pytest.raises(ValueError, match="陈述句"):
        jm.validate(body(criteria=ok, predictions=[{"text": "两周内能不能跑通", "days": 14}]), p)
    got = jm.validate(body(criteria=ok, predictions=[{"text": "是否跑通", "days": 14}, {"text": TEXT, "days": 14}]), p)
    assert [x["text"] for x in got["predictions"]] == [TEXT]
    assert jm.validate(body(criteria=ok, predictions=[]), p)["predictions"] == []


def test_rejudging_voids_only_what_has_not_come_due(tmp_path):
    gw, _, memory, clock, ch, _ = setup(tmp_path, [*FIRST, "好", "好"], [
        body(predictions=[{"text": "明天显存就不够", "days": 1}, {"text": TEXT, "days": 14}]),
        body("modify", refs=("F3",), agreed=met(), predictions=[{"text": "月底能出第一版", "days": 20}])])

    async def scenario():
        await judged(gw, ch)
        clock.advance(days=2)
        await say(gw, "导师借了我 8 张 A100")
        await gw.tools["judgment_update"].call(judgment_id=1, kind="condition", text="可以用 8 张 A100", quote="导师借了我 8 张 A100")
        await settle(gw)
    asyncio.run(scenario())
    store = memory.store
    rows = {r["text"]: r["result"] for r in store.db.execute("SELECT * FROM judgment_predictions")}
    assert rows == {"明天显存就不够": None, TEXT: "void", "月底能出第一版": None}
    r = rec.record(store, clock)[0]
    assert (r["void"], r["waiting"], r["upcoming"]) == (1, 1, 1) and "1 条因重新判断作废" in rec.record_line(r)
    old = ask(gw, "judgment_detail", topic=1, version=1)["predictions"]
    assert [(x["open"], x["label"]) for x in old] == [(True, "到期了，等你标"), (False, "没到期就重新判断了，作废")]
    with pytest.raises(ToolError, match="作废"):
        rec.mark(store, clock, 2, "对")


def test_a_held_verdict_keeps_the_same_prediction_row(tmp_path):
    """结论变了但没用到新内容 → 维持原判：预测还是原来那几条，不作废、不重复。"""
    gw, _, memory, clock, ch, _ = setup(tmp_path, [*FIRST, "好"], [body(), body("go", agreed=met(False))])

    async def scenario():
        await judged(gw, ch)
        await say(gw, "我室友也在做类似的事情")
        await gw.tools["judgment_update"].call(judgment_id=1, kind="condition", text="室友在做类似的事", quote="我室友也在做类似的事情")
        await settle(gw)
    asyncio.run(scenario())
    assert jm.current(memory.store, 1)["change"]["held"]
    rows = memory.store.db.execute("SELECT judgment_id, result FROM judgment_predictions").fetchall()
    assert [tuple(r) for r in rows] == [(jm.current(memory.store, 1)["id"], None)]


def test_model_can_only_pass_on_what_the_user_said(tmp_path):
    gw, store, clock, _ = store_with(tmp_path, topics=1)
    tool = gw.tools["judgment_mark"]
    assert builtin_level(tool, None, "main")[0] == "confirm"          # 每次都过审批卡片
    assert "标成「对」" in tool.describe({"prediction_id": 1, "result": "right"})
    for quote in ("", "它说得很准"):
        with pytest.raises(ToolError):
            asyncio.run(tool.call(prediction_id=1, result="right", quote=quote))
    assert len(rec.due(store, clock)) == 2
    assert not any("auto" in n and n.startswith("judgment") for n in gw.tools)      # 放权没有模型工具


def test_no_rate_until_there_is_enough_and_from_enough_topics(tmp_path):
    _, store, clock, _ = store_with(tmp_path, topics=5)
    mark_all(store, clock, ["right"] * 7 + ["wrong", "unclear"])
    r = rec.record(store, clock)[0]
    assert r["told"] == 8 and r["rate"] is None and not r["can_relax"] and "样本不够" in rec.record_line(r)
    with pytest.raises(ToolError, match="还不能放权"):
        rec.set_auto(store, clock, "research", True)
    _, many, clock2, _ = store_with(tmp_path / "c", topics=4, per=3)
    mark_all(many, clock2, ["right"] * 12)
    assert rec.record(many, clock2)[0]["rate"] is None                # 12 条全对，但只来自 4 件事


def test_relax_is_offered_once_opened_by_the_user_and_taken_back_when_slipping(tmp_path):
    gw, store, clock, _ = store_with(tmp_path, topics=8)
    mark_all(store, clock, ["right"] * 9 + ["wrong"])
    r = rec.record(store, clock)[0]
    assert r["rate"] == 0.9 and r["can_relax"] and not r["auto"]
    items = rec.evening_items(store, clock)
    assert "/判断 auto 科研选题 on" in rec.evening_section(items)
    rec.mark_asked(store, items)
    assert rec.evening_items(store, clock)["relax"] == [] and not rec.record(store, clock)[0]["auto"]      # 只提一次，也不会自己打开
    assert "以后不用等你点" in asyncio.run(gw.command("/判断 auto 科研 on"))
    assert "还不能放权" in ask(gw, "judgment_action", action="auto", category="project", on=True)["text"]
    p = {"category": "research", "facts": PROPOSE["facts"]}
    assert rec.auto_start(store, "standard", p)
    assert not rec.auto_start(store, "ask", p) and not rec.auto_start(store, "readonly", p)
    assert not rec.auto_start(store, "standard", {**p, "facts": []}) and not rec.auto_start(store, "standard", {**p, "category": "project"})
    assert not mark_all(store, clock, ["wrong"])["tightened"]         # 最近 5 条：对对对错错
    out = mark_all(store, clock, ["wrong"])
    assert out["tightened"] and "自动开始已经关掉" in rec.marked_text(out)
    assert not rec.auto_start(store, "standard", p) and not rec.record(store, clock)[0]["can_relax"]


def test_relaxed_category_starts_without_a_click(tmp_path):
    gw, _, memory, _, ch, _ = setup(tmp_path, FIRST, [body()])
    memory.store.kv_set(rec.AUTO_KV, {"research": True})

    async def scenario():
        await say(gw, ASK)
        await settle(gw)
    asyncio.run(scenario())
    assert jm.current(memory.store, 1)["verdict"] == "no"
    assert "已经开始单独判断" in json.dumps(ch.cards[-1], ensure_ascii=False) and "button" not in json.dumps(ch.cards[-1])


def test_decision_card_asks_whether_it_followed_the_judgment(tmp_path):
    gw, _, memory, _, ch, _ = setup(tmp_path, FIRST, [body()])
    asyncio.run(judged(gw, ch))
    store = memory.store
    question = jm.current(store, 1)["question"]
    link = asyncio.run(gw._judged_for(question))
    assert link["topic"] == 1 and asyncio.run(gw._judged_for("晚饭吃面")) is None

    def propose(judgment):
        return dec.propose(store, memory.clock, conclusion="不训 7B 了", reasons=["显存不够"], judgment=judgment)
    plain, asked = propose(None), propose(link)
    buttons = lambda p: [b["text"]["content"] for b in p["card"]["elements"][-1]["actions"]]
    assert buttons(plain) == ["记下", "不记"] and buttons(asked) == ["记下，照判断做", "记下，没照判断", "记下，和它无关", "不记"]
    assert "我判断过这件事：#1" in asked["markdown"]
    value = asked["card"]["elements"][-1]["actions"][1]["value"]
    did = gw.on_card_action(value)["id"]
    assert dec.get_decision(store, did)["source"]["judgment"] == {"topic": 1, "judgment_id": 1, "category": "research", "followed": False}
    asyncio.run(gw.command(f"/决定 confirm {propose(link)['preview_id']} 照做"))
    unrelated = dec.commit(store, memory.clock, propose(link)["preview_id"])
    assert "judgment" not in dec.get_decision(store, unrelated["id"])["source"]
    r = rec.record(store, memory.clock)[0]
    assert (r["followed"], r["not_followed"]) == (1, 1) and "1 次照做、1 次没照做" in rec.record_line(r)
    jm.delete(store, 1)                                              # 删判断：决定留着，只去掉指向它的那一项
    assert dec.get_decision(store, did)["conclusion"] == "不训 7B 了" and "judgment" not in dec.get_decision(store, did)["source"]
    assert store.db.execute("SELECT COUNT(*) FROM judgment_predictions").fetchone()[0] == 0


def test_feishu_card_buttons_and_page_buttons_mark(tmp_path):
    gw, store, clock, _ = store_with(tmp_path, topics=2)
    items = rec.evening_items(store, clock)
    card = rec.evening_card("晚间", items)
    values = [b["value"] for e in card["elements"] if e["tag"] == "action" for b in e["actions"]]
    assert len(values) == 9 and rec.evening_card("晚间", {"predictions": [], "relax": []}) is None
    assert gw.on_card_action(values[0]) == {"text": rec.marked_text({"row": items["predictions"][0], "result": "right", "tightened": False}), "tell": False}
    assert gw.on_card_action({"kind": "judgment_mark", "prediction_id": 99, "action": "right"})["tell"]
    out = ask(gw, "judgment_action", action="mark", prediction=2, result="wrong")
    assert "已标「错」" in out["text"] and len(out["due"]) == 2 and "对 1 条，错 1 条" in out["record"][0]["text"]
    assert ask(gw, "judgment_action", action="mark", prediction=2, result="maybe")["type"] == "error"


def test_backfill_and_export(tmp_path):
    _, store, clock, _ = store_with(tmp_path, topics=1)
    with store.db:
        store.db.execute("DELETE FROM judgment_predictions")
    rec.backfill(store, clock), rec.backfill(store, clock)
    assert len(rec.due(store, clock)) == 2
    rec.mark(store, clock, rec.due(store, clock)[0]["id"], "right")
    path = next(p for p in export_memories(store, tmp_path / "out", fmt="json", clock=clock) if "study" in p.name)
    assert [p["result"] for p in json.loads(path.read_text(encoding="utf-8"))["judgments"][0]["predictions"]] == ["right", None]
