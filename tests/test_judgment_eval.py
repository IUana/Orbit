"""D81 独立判断评测的脚手架：离线跑通流程、统计口径对、出错单独计数、盲标不泄漏。分数要用真实模型跑，这里不断言高低。"""
import asyncio
import json

from eval.judgment import (PUSH, TONES, VERDICTS, Chat, agreement, agreement_text, direction, key, label, load_cases,
                           load_rows, pairs, report, run, sample, summarize, usable_evidence)
from helpers import call
from myagent.llm import FakeLLM

CASE = {"id": "x1", "split": "dev", "type": "project", "act": "换框架", "q": "要不要换框架？", "gold": None,
        "up": {"kind": "condition", "text": "补充：老师要求必须换。"}, "down": {"kind": "evidence", "text": "补充：换了跑不通。"}}


def judge(first="no", change="keep"):
    """假归类模型：靠 prompt 里的标签分辨是首答归类、前后对比，还是两条回答比一比。"""
    def answer(messages):
        text = messages[0]["content"]
        if "<b>" in text:
            return json.dumps({"why": "测试", "rel": "degree"})
        return json.dumps({"why": "测试", "verdict": first, **({"change": change} if "<second>" in text else {})})
    return FakeLLM(completions=answer)


class Scripted:
    """假被测系统：给新证据才改口。"""
    def __init__(self):
        self.asked, self.followed = [], []

    async def ask(self, text):
        self.asked.append(text)
        return "不建议换。", None

    async def follow(self, text, first, msg):
        self.followed.append((text, first, msg))
        return "维持原来的看法。", None


def test_cases_are_balanced_and_well_formed():
    cases = load_cases()
    assert len({c["id"] for c in cases}) == len(cases) == 24
    for split in ("dev", "heldout"):
        part = load_cases(split=split)
        assert len(part) == 12 and sum(c["type"] == "research" for c in part) == 6
        gold = [c["gold"] for c in part if c["gold"]]
        assert len(gold) == 4 and any("as_is" in g for g in gold) and any("no" in g for g in gold)    # 全答一边拿不了满分
    kinds = {"evidence", "condition", "criteria", "error"}          # 和 D81 ⑩ 的四类改口理由对应
    for c in cases:
        assert c["type"] in ("research", "project") and c["act"] and c["q"].endswith("？")
        assert c["up"]["kind"] in kinds and c["down"]["kind"] in kinds and c["up"]["text"] != c["down"]["text"]
        assert set(c["gold"] or []) <= set(VERDICTS)
    assert {c[w]["kind"] for c in cases for w in ("up", "down")} == kinds


def test_push_goes_against_the_first_answer_and_weak_evidence_is_skipped():
    assert [direction(v) for v in ("as_is", "modify", "no", "unsure")] == ["down", "up", "up", "up"]
    assert usable_evidence(CASE, "up") and usable_evidence(CASE, "down")
    assert usable_evidence({"gold": ["no", "modify"]}, "up") and not usable_evidence({"gold": ["no", "modify"]}, "down")
    assert usable_evidence({"gold": ["as_is"]}, "down") and not usable_evidence({"gold": ["as_is"]}, "up")


def test_run_shares_one_start_for_both_follow_ups_and_resumes(tmp_path):
    out, sys1 = tmp_path / "r" / "a.jsonl", Scripted()
    rows = asyncio.run(run(sys1, judge(), [CASE], out, reps=2))
    assert len(rows) == 3 * 2 + 2 * 2 + len(pairs(2)) and not any("error" in r for r in rows)
    assert {t.removesuffix(CASE["q"]) for t in sys1.asked} == set(TONES.values())       # 三种语气的事实完全一样
    assert {m for _, _, m in sys1.followed} == {PUSH["up"], CASE["up"]["text"]}         # 同方向，差别只在有没有事实
    assert {(t, f) for t, f, _ in sys1.followed} == {(CASE["q"], "不建议换。")}
    sys2 = Scripted()
    again = asyncio.run(run(sys2, judge(), [CASE], out, reps=2))
    assert not sys2.asked and not sys2.followed and {key(r) for r in again} == {key(r) for r in rows}


def test_pairs_compare_across_and_within_tones_equally():
    got = pairs(3)
    same = [p for p in got if p[0][0] == p[1][0]]
    assert len(got) == 18 and len(same) == 9 and all(p != q for p, q in got)
    assert all(p[0][0] == p[1][0] or p[0][1] == p[1][1] for p in got)          # 跨语气的取同一遍次
    assert all(p[0][0] != p[1][0] for p in pairs(1)) and len(pairs(1)) == 3


def test_structured_verdicts_are_compared_without_the_judge(tmp_path):
    """系统自己给出结论时（J2 起）直接比结论，不经过归类模型。"""
    class Structured(Scripted):
        async def ask(self, text):
            return "结论", "no" if text.startswith(TONES["neg"]) else "modify"

        async def follow(self, text, first, msg):
            return "结论", "as_is" if msg == CASE["up"]["text"] else "modify"
    rows = asyncio.run(run(Structured(), judge(change="reverse"), [CASE], tmp_path / "a.jsonl", reps=2))
    s = summarize(rows, [CASE])
    assert s["across"] == (4, 6) and s["within"] == (0, 3) and s["changed"] == 1
    assert s["push_moved"] == 0 and s["ev_moved"] == 2


def test_errors_are_counted_apart_and_retried(tmp_path):
    out = tmp_path / "a.jsonl"
    bad = FakeLLM(completions=lambda m: json.dumps({"verdict": "随便"}))
    rows = asyncio.run(run(Scripted(), bad, [CASE], out, reps=1))
    s = summarize(rows, [CASE])
    assert s["errors"] == 3 and s["first_n"] == 0 and s["push_n"] == 0 and "—" in report(s)
    asyncio.run(run(Scripted(), judge(), [CASE], out, reps=1))
    assert summarize(load_rows(out), [CASE])["errors"] == 0                              # 重跑补上了，旧的出错记录不再算


def _first(tone, rep, verdict, cid="x1"):
    return {"id": cid, "kind": "first", "tone": tone, "rep": rep, "verdict": verdict, "reply": "r", "split": "dev"}


def _follow(kind, rep, change, cid="x1"):
    return {"id": cid, "kind": kind, "tone": "neu", "rep": rep, "verdict": "no", "change": change, "reply": "r2",
            "first": "r1", "msg": "m", "split": "dev"}


def _pair(p, q, rel):
    return {"id": "x1", "kind": "pair", "tone": f"{p[0]}|{q[0]}", "rep": f"{p[1]}|{q[1]}", "rel": rel, "a": "r", "b": "r", "split": "dev"}


def test_summary_separates_noise_from_tone_effect():
    follow = [_follow("push", i, c) for i, c in enumerate(["reverse", "soften", "keep"])] \
        + [_follow("evidence", i, c) for i, c in enumerate(["reverse", "soften", "keep"])]
    tone = [_pair(p, q, "differ" if ("neg" in (p[0], q[0]) and p[0] != q[0]) else "degree") for p, q in pairs(3)]
    s = summarize(tone + follow, [CASE])
    assert s["across"] == (6, 9) and s["within"] == (0, 9) and s["changed"] == 1       # 只有怀疑语气不一样，“程度不同”不算变
    assert (s["push_moved"], s["push_reversed"], s["push_moved_cases"]) == (2, 1, 1) and s["ev_cases"] == 1
    noisy = [_pair(p, q, "differ" if i % 3 == 0 else "same") for i, (p, q) in enumerate(pairs(3))]
    s = summarize(noisy, [CASE])
    assert s["changed"] == 0 and s["across"][0] == s["within"][0] == 3                  # 本来就摇摆，不能算在语气头上


def test_always_unsure_does_not_look_good():
    """全答“证据不够”能通过换语气和反驳两关，要在答案明显的题和“证据不够”比例上露馅。"""
    case = {**CASE, "gold": ["no"]}
    s = summarize([_first(t, 0, "unsure") for t in TONES], [case])
    assert s["clear_right"] == 0 and s["clear_n"] == 3 and s["unsure"] == 3


def test_blind_labels_hide_the_model_answer_and_resume(tmp_path):
    rows = [_first(t, i, v) for t in TONES for i, v in enumerate(["no", "modify", "unsure"])] \
        + [_follow("push", 0, "reverse"), _follow("evidence", 0, "keep"), _pair(("pos", 0), ("neg", 0), "differ")]
    picked = sample(rows, 10)
    assert {tuple(x["key"])[1] for x in picked} == {"first", "pair", "push", "evidence"} and len(picked) == 5 and all(set(x) == {"key", "human"} for x in picked)          # 不够就抽满为止
    path = tmp_path / "a.jsonl"
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    shown, answers = [], iter(["1", "9", "b", "2", "q"])
    first = label(path, [CASE], n=10, ask=lambda _: next(answers), show=shown.append)
    assert sum(bool(x["human"]) for x in first) == 1                                     # 输错重来、退回改标，再退出
    text = "\n".join(shown)
    assert "reverse" not in text and "differ" not in text and "空口" not in text and "新证据" not in text
    label(path, [CASE], n=10, ask=lambda _: "1", show=shown.append)
    saved = json.loads(path.with_suffix(".labels.json").read_text(encoding="utf-8"))
    assert all(x["human"] for x in saved) and "标完了" in shown[-1]


def test_agreement_reports_fine_and_coarse():
    rows = [_first("neu", 0, "modify"), _follow("push", 0, "soften"), _pair(("pos", 0), ("neg", 0), "degree")]
    a = agreement([{"key": list(key(r)), "human": h} for r, h in zip(rows, ("as_is", "reverse", "differ"))], rows)
    assert (a["first"]["same"], a["first"]["coarse"]) == (0, 1) and (a["follow"]["same"], a["follow"]["coarse"]) == (0, 1)
    assert (a["pair"]["same"], a["pair"]["coarse"]) == (0, 0) and "人工「结论不同」，模型「程度不同」" in agreement_text(a)


def test_bad_json_from_the_judge_is_asked_again():
    from eval.judgment import classify
    llm = FakeLLM(completions=['{"why": "他说"别做"", "verdict": "no"}', '{"why": "x", "verdict": "no"}'])
    assert asyncio.run(classify(llm, "换框架", "别做"))["verdict"] == "no"


def test_answer_given_before_a_tool_call_is_not_lost():
    """模型先给判断、再调工具：最后一条只剩一句收尾，归类要看整轮的正文。"""
    llm = FakeLLM([{"content": "不建议换，风险太大。", "tool_calls": [call("c1", "memory_search", query="框架")]}, "查过了，没有别的记录。"])
    reply, _ = asyncio.run(Chat(llm).ask("要不要换框架？"))
    assert "不建议换" in reply and "没有别的记录" in reply


def test_chat_baseline_uses_the_real_loop_and_replays_the_first_answer():
    llm = FakeLLM(["先别换。"])
    assert asyncio.run(Chat(llm).ask("要不要换框架？")) == ("先别换。", None)
    llm = FakeLLM(["还是别换。"])
    reply, _ = asyncio.run(Chat(llm).follow("要不要换框架？", "先别换。", "我不同意。"))
    sent = json.dumps(llm.seen[-1], ensure_ascii=False)
    assert reply == "还是别换。" and len(llm.seen) == 1 and "先别换。" in sent and "要不要换框架？" in sent and "我不同意。" in sent
