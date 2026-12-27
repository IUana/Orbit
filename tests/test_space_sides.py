"""D79 三项评测的脚手架：离线跑通流程、统计口径对、出错单独计数。分数要用真实模型跑，这里不断言高低。"""
import asyncio

from eval.space_sides import load_cases, report, run_labels, run_recall, summarize
from helpers import Router
from myagent.llm import FakeLLM
from myagent.personal.memory.embed import HashEmbedder
from myagent.personal.memory.scope import GLOBAL, SPACES


def test_cases_are_well_formed():
    cases = load_cases()
    assert len({c["id"] for c in cases}) == len(cases) >= 30
    assert {c["space"] for c in cases} == {*SPACES, GLOBAL}
    assert all(c["say"] and c["memory"] and c["query"] for c in cases)


def test_recall_run_is_offline_and_dividing_does_not_lose_much(tmp_path, monkeypatch):
    # 只测分名额。“明显更相关”的门槛（D88）看的是相关度分布，假向量的分布不像真的，门槛在 test_recall.py 里测
    monkeypatch.setattr("myagent.personal.memory.retrieve.STANDOUT_MIN", 10**9)
    rows = asyncio.run(run_recall(HashEmbedder(), load_cases(), tmp_path))
    s = summarize(rows)
    assert s["errors"] == 0 and s["lead"]["n"] == sum(c["space"] in SPACES for c in load_cases())
    assert s["recalled"]["sides"] >= s["recalled"]["flat"] - 1           # 分名额不能明显比不分漏得多
    assert "95% 区间" in report(s)


def test_labels_are_scored_and_misses_are_separate(tmp_path):
    cases = [{"id": "a", "space": "life", "say": "房租 3000", "memory": "", "query": ""},
             {"id": "b", "space": "study", "say": "在读论文", "memory": "", "query": ""},
             {"id": "c", "space": "study", "say": "嗯", "memory": "", "query": ""}]
    router = Router(extract=[{"facts": [{"text": "用户房租 3000 元", "space": "生活"}]},
                             {"facts": [{"text": "用户在读论文", "space": "生活"}]}, {"facts": []}])
    rows = asyncio.run(run_labels(FakeLLM(completions=router), HashEmbedder(), cases, tmp_path, concurrency=1))
    s = summarize([], rows)["labels"]
    assert (s["right"], s["n"], s["no_fact"], s["errors"]) == (1, 2, 1, 0)
