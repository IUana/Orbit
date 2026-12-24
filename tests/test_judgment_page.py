"""D81 J4 判断页：正反依据和出处、改口记录、回看旧版本、按钮走账本同一段代码、页面不能改结论。"""
import asyncio
import json
from pathlib import Path

from myagent.personal import judgment_view as jv
from myagent.personal import judgments as jm
from test_judgment_evidence import BAD, SOURCES, cover
from test_judgments import ASK, FIRST, PROPOSE, body, card_value, judged, met, say, settle, setup

DESKTOP = Path(__file__).parent.parent / "desktop" / "renderer"


def ask(gw, type_, **kw):
    return gw.judgments_request({"type": type_, "req": 7, **kw})


def changed_twice(tmp_path):
    """判断 → 不同意 → 给新条件后改口。"""
    gw, _, memory, clock, ch, judge = setup(tmp_path, [*FIRST, "好", "好"], [body(), body("modify", refs=("F3",), agreed=met())])

    async def scenario():
        await judged(gw, ch)
        clock.advance(hours=1)
        ask(gw, "judgment_action", action="object", topic=1, quote="我还是想做")
        clock.advance(hours=1)
        await say(gw, "导师借了我 8 张 A100")
        await gw.tools["judgment_update"].call(judgment_id=1, kind="condition", text="可以用 8 张 A100", quote="导师借了我 8 张 A100")
        busy = ask(gw, "judgments_overview")
        await settle(gw)
        return busy
    return gw, memory, ch, asyncio.run(scenario())


def test_page_shows_both_sides_with_sources_and_how_it_changed(tmp_path):
    gw, _, _, busy = changed_twice(tmp_path)
    assert busy["judgments"][0]["updating"] and busy["req"] == 7
    row = ask(gw, "judgments_overview")["judgments"]
    assert [(r["topic"], r["verdict_label"], r["version"], r["objections"], r["updating"]) for r in row] == [(1, "改了再做", 2, 1, False)]
    d = ask(gw, "judgment_detail", topic=1)
    assert d["current"] and d["verdict_label"] == "改了再做"
    assert d["for"][0]["sources"] == [{"kind": "impression", "label": "未核实", "text": "训 7B 模型通常要多张大显存显卡"}]
    assert d["against"][0]["sources"] == [{"kind": "said", "label": "你说的", "text": "可以用 8 张 A100"}]
    assert d["facts"][-1]["added"] == "条件变了" and d["facts"][0]["added"] is None
    first, no, change = d["timeline"]                                  # 按时间排：第一次判断、异议、重判
    assert (first["verdict_label"], no["kind"], no["quote"]) == ("不做", "objection", "我还是想做")
    assert change["changed"] and change["from_label"] == "不做" and change["why"] == "条件变了" and "A100" in change["quote"]
    assert change["promise"] == "借到 8 张 A100 → 改了再做"
    old = ask(gw, "judgment_detail", topic=1, version=1)
    assert not old["current"] and old["verdict_label"] == "不做" and len(old["facts"]) == 2 and old["timeline"] == d["timeline"]
    assert "没有第 9 版" in ask(gw, "judgment_detail", topic=1, version=9)["text"]
    for bad in (None, "x", 99):
        assert ask(gw, "judgment_detail", topic=bad)["type"] == "error"
    json.dumps(d)


def test_evidence_search_and_review_are_listed(tmp_path):
    gw, _, memory, clock, *_ = setup(tmp_path, [], [])
    p = {"question": "要不要做？", "action": "做", "category": "research", "facts": [], "criteria": [{"text": "新意", "top": True}],
         "sources": SOURCES, "coverage": cover(["笔记（OSError）"])}
    b = jm.validate({**body(refs=("S1",)), "for": [{"text": "能学到东西", "refs": ["E1"]}],
                     "criteria": [{"id": "C1", "finding": "bad", "why": "做过了", "refs": ["S1"]}]}, p)
    jm.save_new(memory.store, clock, p, {**b, "review": {"status": "failed", "independent": False, "draft_verdict": "no", "objections": []}}, None)
    d = ask(gw, "judgment_detail", topic=1)
    assert d["against"][0]["sources"] == [{"kind": "quote", "label": "原文", "text": BAD, "title": "Cannot Self-Correct"}]
    assert d["review"]["label"] == "没有审成" and any("没查成：笔记" in x for x in d["coverage"])
    assert d["papers"] == [{"title": "Cannot Self-Correct", "url": "https://arxiv.org/abs/2310.01798"}]
    assert not d["predictions"][0]["open"]
    clock.advance(days=30)
    assert ask(gw, "judgment_detail", topic=1)["predictions"][0]["open"]


def test_waiting_cards_can_be_started_or_dropped_from_the_page(tmp_path):
    gw, _, memory, _, ch, _ = setup(tmp_path, FIRST, [body()])

    async def scenario():
        await say(gw, ASK)
        other = jm.propose(memory.store, **{**PROPOSE, "question": "要不要换个题目"})["preview_id"]
        cards = ask(gw, "judgments_overview")["cards"]
        assert [c["running"] for c in cards] == [False, False] and cards[0]["id"] == other and "一张 8G" in cards[1]["facts"][0]
        assert len(ask(gw, "judgment_action", action="discard", card=other)["cards"]) == 1
        started = ask(gw, "judgment_action", action="confirm", card=card_value(ch)["preview_id"])
        assert "锁定" in started["text"] and started["cards"][0]["running"]
        await settle(gw)
    asyncio.run(scenario())
    done = ask(gw, "judgments_overview")
    assert not done["cards"] and done["judgments"][0]["verdict"] == "no"


def test_buttons_never_change_a_verdict(tmp_path):
    gw, _, memory, _, ch, _ = setup(tmp_path, FIRST, [body()])
    asyncio.run(judged(gw, ch))
    gw._turn_judgment = None
    out = ask(gw, "judgment_action", action="object", topic=1)
    assert out["type"] == "judgment_result" and "结论没有改" in out["text"] and out["judgments"][0]["verdict"] == "no"
    assert gw._turn_judgment is None                                  # 不会把结论附到正在跑的那一轮回复下面
    memory.store.kv_set("judgment_focus", {})
    assert ask(gw, "judgment_action", action="discuss", topic=1)["text"] == ""
    assert memory.store.kv_get("judgment_focus")["topic"] == 1
    for action in ("update", "edit", "confirm", ""):
        assert ask(gw, "judgment_action", action=action, topic=1)["type"] == "error"
    assert ask(gw, "judgment_action", action="delete", topic=99)["type"] == "error"
    assert jm.current(memory.store, 1)["version"] == 1
    out = ask(gw, "judgment_action", action="delete", topic=1)
    assert "已删除判断 #1" in out["text"] and out["judgments"] == [] and not jm.versions(memory.store, 1)


def test_view_only_reads(tmp_path):
    gw, memory, *_ = changed_twice(tmp_path)
    before = memory.store.db.total_changes
    jv.overview(memory.store, gw.clock), jv.detail(memory.store, gw.clock, 1)
    assert memory.store.db.total_changes == before


def test_external_text_is_never_html():
    src = (DESKTOP / "js" / "judgments.js").read_text(encoding="utf-8")
    assert "innerHTML" not in src and "href" not in src and "insertAdjacent" not in src
