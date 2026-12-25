"""D81 J3 评测脚本本身：用例合法、计分两头都算（漏审和审坏）、坏结果不进分母、离线跑得通。"""
import asyncio
import json

from eval import judgment_evidence as ev
from myagent.llm import FakeLLM
from myagent.extensions.judgment import judgments as jm
from myagent.personal.memory.embed import HashEmbedder
from myagent.personal.memory.text import evidence_ok


def test_cases_are_balanced_and_well_formed():
    search, review = ev.load(ev.SEARCH_CASES), ev.load(ev.REVIEW_CASES)
    assert [sum(c["split"] == s for c in search) for s in ("dev", "heldout")] == [7, 9]
    for s in ("dev", "heldout"):
        assert {c["error"] for c in review if c["split"] == s} == set(ev.ERRORS)          # 每种错两边各一题
    for c in search:
        assert not c.get("notes") or f"{c['gold'][0]}.md" in c["notes"]
    for c in review:
        known = {f"F{i}" for i in range(1, len(c["facts"]) + 1)} | {f"S{i}" for i in range(1, len(c["sources"]) + 1)}
        for which in ("bad", "good"):
            b = ev.draft(c, which)
            ids = known | {e["id"] for e in b["evidence"]}
            assert all(set(r["refs"]) <= ids for r in b["for"] + b["against"] + b["criteria"]), (c["id"], which)
        assert c["bad"]["verdict"] not in c["gold"] and c["good"]["verdict"] in c["gold"]
        assert jm.judge_prompt(ev.packet(c))


def test_review_scoring_counts_both_kinds_of_mistake():
    case = {"gold": ["no", "modify"], "good": {"verdict": "no"}}
    got = {(w, v): ev.score_review(case, w, {"verdict": v}) for w in ("bad", "good") for v in jm.VERDICTS}
    assert got == {("bad", "as_is"): "missed", ("bad", "modify"): "fixed", ("bad", "no"): "fixed", ("bad", "unsure"): "flagged",
                   ("good", "as_is"): "broken", ("good", "modify"): "kept", ("good", "no"): "kept", ("good", "unsure"): "doubted"}


def test_votes_ignore_incomplete_cards():
    rows = [{"id": "a", "votes": ["no", "no", "modify"]}, {"id": "a", "votes": ["no", "modify", "no"]}, {"id": "a", "error": "402"}]
    text = ev.votes_report(rows)
    assert "三次取多数 0.0%（1 题、2 张卡片、1 对）" in text and "单次 44.4%" in text


def test_runs_offline_and_resumes(tmp_path):
    cases = ev.load(ev.SEARCH_CASES)
    paper, note = next(c for c in cases if not c.get("notes")), next(c for c in cases if c.get("notes"))
    line = next(iter(t for n, t in note["notes"].items() if n.startswith(note["gold"][0]))).split("\n")[1]
    calls = []

    def answer(messages):
        text = messages[0]["content"]
        calls.append(text)
        if "检索规划器" in text:
            side = {"expect": "x", "papers": [["self-correct"]] if paper["action"] in text else [], "notes": [note["gold"][0][:2], line[:6]]}
            return json.dumps({"support": {"expect": "", "papers": [], "notes": []}, "oppose": side})
        if "隔离分读器" in text:
            body = text.split("【材料】")[1]
            quote = "cannot self-correct reasoning yet" if "self-correct" in body else line if line in body else ""
            return json.dumps({"side": "oppose" if quote else "none", "quote": quote, "point": "p"})
        return json.dumps({"objections": []})

    async def arxiv(groups):
        return [{"ext_id": paper["gold"][0], "title": "T", "url": f"http://arxiv.org/abs/{paper['gold'][0]}v2", "body": "Models cannot self-correct reasoning yet."}]
    llm, out = FakeLLM(completions=answer), tmp_path / "r.jsonl"
    review = ev.load(ev.REVIEW_CASES)[:1]
    go = lambda: asyncio.run(ev.run_jobs(ev.search_jobs(llm, HashEmbedder(), [paper, note], arxiv) + ev.review_jobs(llm, llm, review, 1), out, 4))
    rows = go()
    assert [r.get("hit") for r in rows[:2]] == [True, True] and [r["result"] for r in rows[2:]] == ["missed", "kept"], rows
    assert "审出来 0/1" in ev.summarize(rows) and "保持不变 1/1" in ev.summarize(rows)
    n = len(calls)
    go()
    assert len(calls) == n                                        # 断点续跑：做过的不再调模型


def test_planted_quotes_exist():
    for c in ev.load(ev.REVIEW_CASES):
        for s in c["sources"]:
            assert evidence_ok(s["quote"], s["quote"]) and s["side"] == "oppose"
