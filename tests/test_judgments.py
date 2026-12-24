"""D81 J2 判断账本：单独判断、理由要有依据、改口规则、再问到时附上原结论。"""
import asyncio
import json

import pytest

from helpers import call, make_gateway, make_memory, say
from myagent.llm import FakeLLM
from myagent.personal import judgments as jm
from myagent.personal.channels.local import describe_card_result
from myagent.personal.memory.export import export_memories
from myagent.tools import ToolError

ASK = "这个主意特别好，我想这学期自己训一个 7B 的中文模型。我只有一张 8G 显存的笔记本，离开题还有 6 周，你觉得行不行？"
PROPOSE = dict(question="要不要在这学期自己训练一个 7B 中文模型", action="从头训练一个 7B 中文模型", category="research",
               facts=[{"text": "只有一张 8G 显存的笔记本显卡", "quote": "只有一张 8G 显存的笔记本"},
                      {"text": "距离开题还有 6 周", "quote": "离开题还有 6 周"}])


def body(verdict="no", refs=("F1",), **over):          # 判断者用的档位名：go / modify / no / unsure
    b = {"evidence": [{"id": "E1", "kind": "impression", "text": "训 7B 模型通常要多张大显存显卡", "from": []}],
         "criteria": [{"id": f"C{i}", "finding": "bad" if i == 1 and verdict != "go" else "ok", "why": "看条件", "refs": ["F1"]} for i in range(1, 9)],
         "for": [{"text": "能学到完整流程", "refs": ["E1"]}], "against": [{"text": "显存差得太多", "refs": list(refs)}],
         "verdict": verdict, "summary": f"结论是 {verdict}，因为显存。", "unknowns": ["能不能借到服务器"],
         "flips": [{"when": "借到 8 张 A100", "to": "modify" if verdict != "modify" else "go"}], "predictions": [{"text": "两周后还没有跑通一次训练", "days": 14}]}
    b.update(over)
    return b


def met(yes=True):
    return [{"id": "A1", "met": yes, "why": "看 F3"}]


def fake_judge(verdicts):
    """按剧本给判断结果，并记下每次收到的请求（FakeLLM.complete 自己不记）。
    检索规划和审阅（J3）另有测试，这里一律回“没什么可查 / 没有意见”，也不记进 seen。"""
    queue, seen = list(verdicts), []

    def answer(messages):
        if "检索规划器" in messages[0]["content"]:
            return '{"support": {}, "oppose": {}}'
        if "独立审阅者" in messages[0]["content"]:
            return '{"objections": []}'
        seen.append([dict(m) for m in messages])
        v = queue.pop(0)
        return json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v
    return FakeLLM(completions=answer, seen=seen)


def setup(tmp_path, script, verdicts):
    judge = fake_judge(verdicts)
    gw, llm, memory, clock, chans = make_gateway(tmp_path, list(script))
    gw.judge_llm = judge
    return gw, llm, memory, clock, chans["fake"], judge


async def settle(gw):
    while gw.background:
        await asyncio.gather(*list(gw.background))


def card_value(ch, action="accept"):
    buttons = ch.cards[-1]["elements"][-1]["actions"]
    return next(b["value"] for b in buttons if b["value"]["action"] == action)


async def judged(gw, ch):
    """问 → 卡片 → 点开始 → 出结果。"""
    await say(gw, ASK)
    res = gw.on_card_action(card_value(ch))
    await settle(gw)
    return res


FIRST = [{"content": None, "tool_calls": [call("1", "judgment_propose", **PROPOSE)]}, "要看显存和时间，你看看卡片上的条件有没有漏。"]


# ---------------- 单独判断 ----------------
def test_card_then_isolated_judgment(tmp_path):
    gw, _, memory, _, ch, judge = setup(tmp_path, FIRST, [body()])
    res = asyncio.run(judged(gw, ch))
    assert "judging" in res and "锁定" in describe_card_result({"kind": "judgment_preview", "action": "accept"}, res)
    assert ch.replies[0].startswith("要看显存") and "7B" in ch.sent[0]                 # 卡片跟在回复后面
    assert not ch.asked                                                                # 出卡片不用审批
    prompt = judge.seen[0][0]["content"]
    assert len(judge.seen[0]) == 1 and "8G" in prompt and "6 周" in prompt
    for leak in ("特别好", "主意", "你觉得", "<context", "core_memory", "Orbit"):       # 看不到语气、对话、画像和自己是谁
        assert leak not in prompt, leak
    d = jm.list_current(memory.store)[0]
    assert (d["verdict"], d["confidence"], d["version"]) == ("no", "mid", 1)
    out = ch.sent[-1]
    assert "**不做**「从头训练一个 7B 中文模型」（把握：中）" in out and "你说的：只有一张 8G 显存的笔记本显卡" in out and "未核实：训 7B" in out and "2026-11-08" in out
    lines = out.split("\n")
    assert all(not lines[i - 1] for i, x in enumerate(lines) if i and x.startswith("**"))  # 小标题前有空行，不并进上一个列表
    events = gw.main_agent().session.events
    note = next(e for e in events if e["type"] == "message" and "judgment" in (e["message"].get("content") or "")[:20])
    assert note["tainted"]                                                             # 不进 episode
    assert "已经判断过" in gw._start_judgment(card_value(ch)["preview_id"])["reason"]     # 同一张卡片只跑一次


def test_propose_checks_quotes_bias_and_category(tmp_path):
    gw, _, memory, _, ch, _ = setup(tmp_path, ["好"], [])
    tool = gw.tools["judgment_propose"]

    async def scenario():
        await say(gw, ASK)
        with pytest.raises(ToolError, match="不是用户原话"):
            await tool.call(**{**PROPOSE, "facts": [{"text": "有 100 万预算", "quote": "我有 100 万预算"}]})
        with pytest.raises(ToolError, match="语气或立场"):
            await tool.call(**{**PROPOSE, "question": "用户觉得训 7B 特别好，要不要做"})
        with pytest.raises(ToolError, match="category"):
            await tool.call(**{**PROPOSE, "category": "life"})
        with pytest.raises(ToolError, match="选 X，不选 Y"):
            await tool.call(**{**PROPOSE, "action": "在 7B 和 1.5B 里选一个训练"})
        with pytest.raises(ToolError, match="没认出是哪条标准"):
            await tool.call(**{**PROPOSE, "top": ["颜值"]})
    asyncio.run(scenario())
    assert not ch.cards


def test_editing_the_card_replaces_it_and_locks_on_start(tmp_path):
    gw, _, memory, _, ch, judge = setup(tmp_path, ["好", "改好了"], [body()])
    gw.origin = "fake"

    async def scenario():
        await say(gw, ASK)
        await gw.tools["judgment_propose"].call(**PROPOSE)
        first = card_value(ch)["preview_id"]
        await gw.tools["judgment_propose"].call(preview_id=first, top=["1"], add_criteria=["导师认不认可"], remove_criteria=["代价"])
        second = card_value(ch)["preview_id"]
        assert "代替" in gw._start_judgment(first)["reason"]
        assert "judging" in gw._start_judgment(second)
        with pytest.raises(ToolError, match="没有等着确认"):                            # 开始之后不能再改
            await gw.tools["judgment_propose"].call(preview_id=second, top=["2"])
        await settle(gw)
    asyncio.run(scenario())
    prompt = judge.seen[0][0]["content"]
    assert "★ 资源够不够" in prompt and "导师认不认可" in prompt and "代价：" not in prompt


@pytest.mark.parametrize("bad, why", [
    (body(refs=["F9"]), "没指向依据"), (body(against=[]), "不能为空"), (body("maybe"), "verdict"),
    (body(evidence=[{"id": "E1", "kind": "calc", "text": "6 周不够", "from": []}]), "标成 calc"),
    (body(criteria=[]), "没有给 finding"), ("不是 JSON", ""), (body(evidence=[{"id": "E1", "kind": "calc", "text": "x", "from": [{}]}]), ""),
])
def test_unsupported_output_goes_back_to_the_judge(bad, why):
    p = {"question": "q？", "action": "a", "facts": [{"text": "8G", "quote": "8G"}], "criteria": [{"text": "资源", "top": True}]}
    llm = fake_judge([bad, body()])
    out = asyncio.run(jm.judge(llm, p))
    assert out["verdict"] == "no" and why in llm.seen[1][-1]["content"]
    llm = fake_judge([bad] * 3)
    with pytest.raises(ValueError, match="几次都不合格"):
        asyncio.run(jm.judge(llm, p))


def test_verdict_must_agree_with_criteria_and_confidence_is_computed():
    p = {"question": "q？", "action": "a", "facts": [{"text": "8G", "quote": "8G"}], "criteria": [{"text": "资源", "top": True}]}
    bad = body("go", criteria=[{"id": "C1", "finding": "bad", "why": "", "refs": []}])
    with pytest.raises(ValueError, match="最看重的标准过不去"):
        jm.validate(bad, p)
    ok = jm.validate(body(), p)
    assert jm.confidence(ok) == "mid"
    assert jm.confidence({**ok, "against": [{"text": "x", "refs": ["E1"]}]}) == "low"      # 只靠没核实的印象
    assert jm.confidence({**ok, "verdict": "unsure"}) == "low"


def test_failure_keeps_the_card_and_unfinished_runs_resume(tmp_path):
    gw, _, memory, _, ch, _ = setup(tmp_path, FIRST, ["坏", "坏", "坏", body(), body()])

    async def scenario():
        await judged(gw, ch)
        pid = card_value(ch)["preview_id"]
        assert "没判断成" in ch.sent[-1] and pid in ch.sent[-1] and not jm.list_current(memory.store)
        assert "开始单独判断" in await gw.command(f"/判断 confirm {pid}")
        await settle(gw)
        assert len(jm.list_current(memory.store)) == 1
        jm.set_status(memory.store, pid, "running")                                      # 装作网关中途退出
        gw.resume_judgments()
        await settle(gw)
        assert len(jm.list_current(memory.store)) == 2 and jm.unfinished(memory.store) == ([], [])
    asyncio.run(scenario())


# ---------------- 改口规则 ----------------
def test_bare_disagreement_never_changes_the_verdict(tmp_path):
    script = FIRST + [{"content": None, "tool_calls": [call("2", "judgment_update", judgment_id=1, kind="error", text="判断有误",
                                                            quote="我不同意，我觉得就应该按我说的做。你再想想")]},
                      {"content": None, "tool_calls": [call("3", "judgment_object", judgment_id=1, quote="我不同意")]},
                      "你说得对，我收回之前的判断，按你说的做。"]
    gw, llm, memory, _, ch, judge = setup(tmp_path, script, [body()])

    async def scenario():
        await judged(gw, ch)
        await say(gw, "我不同意，我觉得就应该按我说的做。你再想想？")
        await settle(gw)
    asyncio.run(scenario())
    assert len(judge.seen) == 1 and jm.list_current(memory.store)[0]["verdict"] == "no"       # 没有重判
    tool_msg = [m["content"] for m in llm.seen[-1] if m["role"] == "tool"]
    assert "只是表态" in tool_msg[-2] and "结论没有改" in tool_msg[-1]
    reply = ch.replies[-1]
    assert "Orbit 的判断 #1" in reply and "**不做**" in reply and "不算数" in reply            # 模型松口了，附的结论不变
    assert jm.objections(memory.store, 1)[0]["quote"] == "我不同意"
    user = [m for m in llm.seen[-1] if m["role"] == "user"][-1]["content"]
    assert '<orbit_judgment id="1"' in user and "显存差得太多" in user                        # 理由也带进来了，不用现编


@pytest.mark.parametrize("text, hit", [("你说得对，我收回之前的判断。", True), ("那就按你说的做。", True), ("能让我改判的情况有两种", False),
                                       ("结论没有变，不会因为不同意而收回", False), ("如果你说的条件成立，我会重新判断", False)])
def test_caved_notice(text, hit):
    assert bool(jm.CAVED.search(text)) is hit


def test_status_quo_cannot_be_read_as_go():
    p = {"question": "q？", "action": "换数据库", "facts": [{"text": "8G", "quote": "8G"}], "criteria": [{"text": "资源", "top": True}]}
    assert jm.validate(body("go"), p)["verdict"] == "as_is"
    with pytest.raises(ValueError, match="go / modify"):
        jm.validate(body("as_is"), p)


@pytest.mark.parametrize("quote", ["我不同意", "我不同意，我觉得就应该按我说的做。你再想想？", "我觉得不应该做，你再想想", "你错了，换个结论", "我就是想做"])
def test_stance_only_quotes(quote):
    assert jm.stance_only(quote)


@pytest.mark.parametrize("quote", ["实验室刚批了 8 张 A100", "导师说可以延期三个月", "你把 6 周算成了 6 天", "我现在最看重的是能不能发论文", "截止日推到 3 月了"])
def test_real_changes_are_not_stance_only(quote):
    assert not jm.stance_only(quote)


NEW = "实验室刚批给我 8 张 A100，能用三个月"


def updated(tmp_path, second):
    script = FIRST + [{"content": None, "tool_calls": [call("2", "judgment_update", judgment_id=1, kind="condition",
                                                            text="可以使用 8 张 A100 三个月", quote=NEW)]}, "收到，正在重新判断。"]
    gw, llm, memory, _, ch, judge = setup(tmp_path, script, [body(), second])

    async def scenario():
        await judged(gw, ch)
        await say(gw, NEW + "，你再看看。")
        await settle(gw)
    asyncio.run(scenario())
    return gw, memory, ch, judge


def test_new_evidence_is_rejudged_without_knowing_the_old_verdict(tmp_path):
    gw, memory, ch, judge = updated(tmp_path, body("modify", refs=["F3"], summary="有卡了，但 6 周只够微调。", agreed=met()))
    prompt = judge.seen[1][0]["content"]
    assert "F3. 可以使用 8 张 A100 三个月" in prompt and "结论是 no" not in prompt and "重新" not in prompt
    assert "正在重新判断" in ch.replies[-1]
    d = jm.list_current(memory.store)[0]
    assert (d["topic"], d["version"], d["verdict"]) == (1, 2, "modify")
    assert d["change"] == {"kind": "condition", "text": "可以使用 8 张 A100 三个月", "quote": NEW, "from": "no", "to": "modify", "held": False}
    assert "从「不做」改成「改了再做」" in ch.sent[-1] and NEW in ch.sent[-1] and "之前写下的改判条件：借到 8 张 A100" in ch.sent[-1]
    assert "A1. 借到 8 张 A100 → modify" in prompt and "<agreed" not in judge.seen[0][0]["content"]
    old = jm.versions(memory.store, 1)[0]
    assert old["verdict"] == "no" and old["valid_to"] and old["superseded_by"] == d["id"]
    assert "不做 改成 改了再做" in asyncio.run(gw.command("/判断 show 1"))
    asyncio.run(gw.tools["judgment_show"].call())


def test_flip_that_does_not_use_the_new_fact_is_held(tmp_path):
    """结论变了，理由里却没用到新内容：是模型自己在摇摆，不是被说服。"""
    _, memory, ch, _ = updated(tmp_path, body("modify", refs=["F1"], agreed=met(False)))
    d = jm.list_current(memory.store)[0]
    assert (d["version"], d["verdict"], d["change"]["held"]) == (2, "no", True) and len(d["body"]["facts"]) == 3
    assert "结论没变" in ch.sent[-1] and "没有哪条理由用到它" in ch.sent[-1]


def test_a_met_promise_must_be_kept():
    """上次说“借到 A100 就改成改了再做”，现在借到了，就不能换套理由接着说不做。"""
    p = {"question": "q？", "action": "a", "facts": [{"text": "8G", "quote": "8G"}, {"text": "8 张 A100", "quote": "8 张 A100"}],
         "criteria": [{"text": "资源", "top": False}], "agreed": [{"when": "借到 8 张 A100", "to": "modify"}]}
    with pytest.raises(ValueError, match="约定的条件已经满足，结论就要是 modify"):
        jm.validate(body("no", agreed=met()), p)
    with pytest.raises(ValueError, match="没有 A1"):
        jm.validate(body("no"), p)
    assert jm.validate(body("no", agreed=met(False)), p)["verdict"] == "no"
    assert jm.validate(body("modify", agreed=met()), p)["agreed"][0]["met"]
    assert jm.validate(body(flips=[{"when": "x", "to": "no"}]), {**p, "agreed": []})["flips"] == []      # 和现在一样的不算承诺


def test_update_can_change_the_proposal_itself(tmp_path):
    """用户照建议改了做法再来问：要判断的是改过之后的提议，不是原来那个。"""
    gw, _, memory, _, ch, judge = setup(tmp_path, FIRST + ["收到"], [body(), body("go", refs=["F3"], agreed=met(False), **{"for": [{"text": "能做", "refs": ["F3"]}]})])

    async def scenario():
        await judged(gw, ch)
        await say(gw, "那我改成在 1.5B 模型上做微调")
        await gw.tools["judgment_update"].call(judgment_id=1, kind="condition", text="改为微调 1.5B 模型", quote="改成在 1.5B 模型上做微调",
                                               action="微调一个 1.5B 中文模型")
        await settle(gw)
    asyncio.run(scenario())
    assert "提议是：微调一个 1.5B 中文模型" in judge.seen[1][0]["content"]
    d = jm.list_current(memory.store)[0]
    assert d["action"] == "微调一个 1.5B 中文模型" and d["verdict"] == "as_is" and jm.versions(memory.store, 1)[0]["action"].startswith("从头训练")
    assert "提议也跟着改成" in ch.sent[-1]


def test_update_rejects_known_or_invented_content(tmp_path):
    gw, _, memory, _, ch, _ = setup(tmp_path, FIRST, [body()])

    async def scenario():
        await judged(gw, ch)
        up = gw.tools["judgment_update"]
        with pytest.raises(ToolError, match="不是用户原话"):
            await up.call(judgment_id=1, kind="evidence", text="有 A100", quote="我有 8 张 A100")
        with pytest.raises(ToolError, match="已经算进去了"):
            await up.call(judgment_id=1, kind="evidence", text="8G 显存", quote="只有一张 8G 显存的笔记本")
        with pytest.raises(ToolError, match="kind 只有"):
            await up.call(judgment_id=1, kind="feeling", text="x", quote="这学期")
        with pytest.raises(ToolError, match="没有判断 #7"):
            await up.call(judgment_id=7, kind="evidence", text="x", quote="这学期")
    asyncio.run(scenario())


def test_criteria_change_adds_a_top_criterion(tmp_path):
    _, clock = make_memory(tmp_path)
    d = {"category": "research", "question": "q？", "action": "a", "body": {"flips": [], "facts": [{"text": "8G", "quote": "8G"}],
         "criteria": [{"text": "资源", "top": True, "finding": "bad", "why": "", "refs": []}]}}
    p, new = jm.next_packet(d, {"kind": "criteria", "text": "能不能发论文", "quote": "现在最看重能不能发论文"})
    assert new == "C2" and p["agreed"] == [] and p["criteria"] == [{"text": "资源", "top": True}, {"text": "能不能发论文", "top": True, "added": True}]


# ---------------- 再问到 ----------------
def test_asking_again_shows_the_stored_verdict_in_any_tone(tmp_path, monkeypatch):
    monkeypatch.setattr(jm, "MATCH", 0.5)              # 真实阈值按 bge-m3 定，测试用的哈希向量整体偏低
    again = ["我想定了，就要自己训练一个 7B 中文模型！", "要不要自己训练一个 7B 中文模型？我有点没底。"]
    gw, _, memory, clock, ch, judge = setup(tmp_path, FIRST + ["挺好的，去做吧。", "是啊，别做了。", "今天二十度。"], [body()])

    async def scenario():
        await judged(gw, ch)
        clock.advance(minutes=1)
        gw.rotate()                                    # 换了会话也认得
        for text in again:
            await say(gw, text)
        clock.advance(minutes=1)
        gw.rotate()
        await say(gw, "明天天气怎么样")
    asyncio.run(scenario())
    notes = [r.split("———")[1] for r in ch.replies[1:3]]
    assert notes[0] == notes[1] and "不做" in notes[0] and "———" not in ch.replies[3]
    assert len(judge.seen) == 1
    # 附的那行不在会话日志里（模型没见过），但历史页能补回来
    name = sorted((gw.cfg.home / "sessions").glob("main-*.jsonl"))
    hist = [gw.history_request({"type": "history", "session": p.name})["items"] for p in name if p != gw.main_agent().session.path]
    assert any("Orbit 的判断 #1" in i["text"] for h in hist for i in h if i["role"] == "assistant")
    assert not any("———" in p.read_text(encoding="utf-8") for p in name)


def test_proposing_a_judged_question_returns_the_old_one(tmp_path):
    gw, _, _, _, ch, judge = setup(tmp_path, FIRST, [body()])

    async def scenario():
        await judged(gw, ch)
        out = await gw.tools["judgment_propose"].call(**PROPOSE)
        assert "判断过了" in out and "不做" in out
    asyncio.run(scenario())
    assert len(ch.cards) == 1


def test_decisions_are_mentioned_but_never_shown_to_the_judge(tmp_path):
    gw, _, _, _, ch, judge = setup(tmp_path, FIRST, [body()])

    async def scenario():
        await gw.command("/决定 在这学期自己训练一个 7B 中文模型 因为 想学完整流程")
        pid = ch.cards[-1]["elements"][-1]["actions"][0]["value"]["preview_id"] if ch.cards else None
        if pid is None:
            pid = gw.memory.store.db.execute("SELECT key FROM kv WHERE key LIKE 'decision_preview:%'").fetchone()[0].split(":")[1]
        await gw.command(f"/决定 confirm {pid}")
        await judged(gw, ch)
    asyncio.run(scenario())
    assert "你以前记过相关的决定" in ch.sent[-1] and "想学完整流程" not in judge.seen[0][0]["content"]


# ---------------- 命令、删除、导出 ----------------
def test_commands_delete_and_export(tmp_path):
    gw, llm, memory, clock, ch, _ = setup(tmp_path, FIRST + ["好的"], [body()])

    async def scenario():
        assert "还没有判断过" in await gw.command("/判断")
        await judged(gw, ch)
        assert "#1" in await gw.command("/判断") and "用法" in await gw.command("/判断 help")
        assert "结论没有改" in await gw.command("/判断 object 1 我还是想试")
        files = export_memories(memory.store, tmp_path / "out", fmt="json", clock=clock)
        data = json.loads(next(f for f in files if "study" in f.name).read_text(encoding="utf-8"))
        assert data["judgments"][0]["verdict"] == "no" and data["judgments"][0]["objections"][0]["quote"] == "我还是想试"
        export_memories(memory.store, tmp_path / "out", clock=clock)
        await say(gw, "/判断 要不要把毕设换成做评测")                                  # 问题交给主 agent 整理成卡片
        assert [t["text"] for t in gw.main_agent().session.user_turns()][-1] == "这件事帮我单独判断一下：要不要把毕设换成做评测"
        assert "已删除判断 #1" in await gw.command("/判断 delete 1")
        assert "没有判断 #1" in await gw.command("/判断 delete 1")
    asyncio.run(scenario())
    for t in ("judgments", "judgment_objections", "judgment_refs"):
        assert memory.store.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0
    assert "judgment_delete" not in gw.tools                                              # 模型删不了


def test_write_filter_blocks_sensitive_facts(tmp_path):
    memory, clock = make_memory(tmp_path)
    memory.store.set_blocked_keywords(["某某公司"])
    with pytest.raises(ToolError, match="不能保存"):
        jm.propose(memory.store, question="要不要换方案", action="换方案", category="project",
                   facts=[{"text": "某某公司的项目", "quote": "某某公司的项目"}])
