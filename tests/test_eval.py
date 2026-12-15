"""评测管线的测试：用假模型把一道中文“知识更新”题从写入跑到判分，并检查各个基线都能跑通。"""
import asyncio
import json
from pathlib import Path

from helpers import MARKERS, Router
from eval.judge import agreement, judge_prompt
from eval.run import load, report, run_one
from eval.systems import build, parse_date
from myagent.llm import FakeLLM
from myagent.personal.memory.embed import HashEmbedder

CASES = Path(__file__).parent.parent / "eval" / "zh_cases.jsonl"


def fake_llm():
    router = Router(extract=[{"facts": [{"text": "用户用 venv 管理 Python 环境", "importance": 5}]},
                             {"facts": [{"text": "用户把 Python 环境从 venv 换成了 conda", "importance": 6}]}],
                    update=[{"ops": [{"fact": 0, "op": "UPDATE", "target": 0, "text": "用户用 conda 管理 Python 环境（之前用 venv）"}]}])

    def complete(messages):
        text = messages[-1]["content"]
        if "根据下面的记忆回答用户的问题" in text:          # reader：把召回到的第一条当答案
            recalled = text.split("<recalled_memories>")[1] if "<recalled_memories>" in text else ""
            lines = [l for l in recalled.strip().splitlines() if l.startswith("- ") and "失效" not in l]
            return lines[0] if lines else "不知道"
        if "只回答 yes 或 no" in text:                       # judge
            return "yes" if "conda" in text.split("模型回答：")[1] else "no"
        if any(m in "\n".join(x["content"] for x in messages) for m in MARKERS.values()):
            return router(messages)
        return "（空）"
    return FakeLLM(completions=complete), router


def test_parse_longmemeval_dates():
    assert parse_date("2023/05/20 (Sat) 02:21").hour == 2
    assert parse_date("2026/10/25 (Sun) 09:00").day == 25


def test_zh_knowledge_update_end_to_end():
    item = load(CASES, None)[0]
    llm, router = fake_llm()

    async def scenario():
        row = await run_one(item, "ours", llm, llm, HashEmbedder(), "zh", asyncio.Semaphore(1))
        assert row["correct"] and "conda" in row["hypothesis"]
        assert len(router.calls["episode"]) == 2       # 每段历史会话都走了 archive
    asyncio.run(scenario())


def test_baselines_run():
    item = load(CASES, None)[0]
    llm, _ = fake_llm()

    async def scenario():
        for name in ("none", "full_context", "memory_md", "ours-add_only", "ours-facts_only", "ours-vector_only"):
            system = build(name, llm, HashEmbedder())
            for date, turns in zip(item["haystack_dates"], item["haystack_sessions"]):
                await system.ingest(turns, parse_date(date))
            assert isinstance(await system.answer(item["question"], parse_date(item["question_date"])), str)
            if hasattr(system, "close"):
                system.close()
    asyncio.run(scenario())


def test_stratified_sampling_and_report(tmp_path):
    rows = [{"question_id": f"q{i}{'_abs' if i % 5 == 0 else ''}", "question_type": t, "haystack_dates": [],
             "haystack_sessions": [], "question": "", "answer": "", "question_date": "2026/10/25"}
            for i, t in enumerate(["knowledge-update", "temporal-reasoning"] * 10)]
    p = tmp_path / "d.json"
    p.write_text(json.dumps(rows), encoding="utf-8")
    sample = load(p, 3)
    types = [("abstention" if r["question_id"].endswith("_abs") else r["question_type"]) for r in sample]
    assert sorted(set(types)) == ["abstention", "knowledge-update", "temporal-reasoning"]
    assert all(types.count(t) <= 3 for t in set(types))
    assert "overall" in report([{"question_type": "x", "correct": True}, {"question_type": "x", "correct": False}])


def test_judge_templates_and_calibration():
    assert "off-by-one" in judge_prompt("temporal-reasoning", "q", "a", "r")
    assert "unanswerable" in judge_prompt("single-session-user", "q", "a", "r", abstention=True)
    assert "最新信息" in judge_prompt("knowledge-update", "q", "a", "r", lang="zh")
    assert agreement({"a": True, "b": False, "c": True}, {"a": True, "b": True, "c": True}) == 2 / 3

def test_run_appends_each_result_and_resumes(tmp_path, monkeypatch):
    """S 版一题几十分钟：每题跑完立即追加写入，中途停掉再跑只补没跑完的题（12-13）。"""
    import argparse
    import asyncio
    import json
    import eval.run as run_mod
    for k, v in {"LLM_MODEL_ID": "fake", "LLM_API_KEY": "fake", "LLM_BASE_URL": "http://127.0.0.1:9",
                 "EMB_MODEL_ID": "fake", "EMB_API_KEY": "fake", "EMB_BASE_URL": "http://127.0.0.1:9"}.items():
        monkeypatch.setenv(k, v)
    data = tmp_path / "data.jsonl"
    data.write_text("\n".join(json.dumps({"question_id": f"q{i}", "question_type": "single-session-user"})
                              for i in range(3)), encoding="utf-8")
    out = tmp_path / "out.jsonl"
    seen, stop_once = [], [True]

    class Stopped(Exception):
        pass

    async def fake_run_one(item, *a, **k):
        seen.append(item["question_id"])
        if item["question_id"] == "q2" and stop_once:
            stop_once.pop()
            raise Stopped()                # 模拟第一次跑到 q2 时被停掉（不能用 KeyboardInterrupt：pytest 会当成整场中断）
        return {"question_id": item["question_id"], "question_type": "x", "hypothesis": "h", "correct": True}
    monkeypatch.setattr(run_mod, "run_one", fake_run_one)
    args = argparse.Namespace(data=str(data), n_per_type=None, seed=0, system="ours", lang="en", concurrency=1, out=str(out))
    try:
        asyncio.run(run_mod.main_async(args))
    except Stopped:
        pass
    assert [json.loads(l)["question_id"] for l in out.read_text(encoding="utf-8").splitlines()] == ["q0", "q1"]
    seen.clear()
    asyncio.run(run_mod.main_async(args))
    assert seen == ["q2"]
    assert sorted(json.loads(l)["question_id"] for l in out.read_text(encoding="utf-8").splitlines()) == ["q0", "q1", "q2"]
