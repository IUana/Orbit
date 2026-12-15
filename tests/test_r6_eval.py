"""R6 评测管线的离线测试：限流包装按题记账、推荐回放的防泄漏与去重、指标与泄漏率表。不联网、不读 PA_HOME。"""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from eval.recommend import day_pairs, labels, replay, report, summarize
from eval.robust import Robust, track
from eval.space_probe import leak_table

TZ = ZoneInfo("Asia/Shanghai")


class RateLimitError(Exception):
    pass


class Flaky:
    """前 n 次调用抛限流，之后正常。"""
    def __init__(self, n, exc=RateLimitError("Error code: 429")):
        self.n, self.calls, self.exc, self.dim = n, 0, exc, 8

    async def complete(self, messages, **kw):
        self.calls += 1
        if self.calls <= self.n:
            raise self.exc
        return "ok"


async def _nosleep(_):
    pass


def test_robust_retries_rate_limit_then_succeeds():
    inner = Flaky(2)
    llm = Robust(inner, attempts=4, sleep=_nosleep)

    async def go():
        fails = track()
        return await llm.complete([]), fails
    out, fails = asyncio.run(go())
    assert out == "ok" and inner.calls == 3 and fails == []
    assert llm.dim == 8          # 其它属性透传


def test_robust_records_swallowed_failure_in_spawned_task():
    """ours 的后台记忆任务吞异常：失败仍要记到发起它的那道题上，而且不串到别的题。"""
    llm = Robust(Flaky(99), attempts=2, sleep=_nosleep)

    async def question(fail: bool):
        fails = track()

        async def background():
            try:
                await llm.complete([]) if fail else None
            except Exception:
                pass                  # 模拟 MemoryManager.spawn 吞掉异常
        await asyncio.create_task(background())
        return fails

    async def go():
        return await asyncio.gather(question(True), question(False))
    bad, good = asyncio.run(go())
    assert len(bad) == 1 and "RateLimitError" in bad[0]
    assert good == []


def test_robust_does_not_retry_other_errors():
    inner = Flaky(1, exc=ValueError("bad request"))
    llm = Robust(inner, attempts=5, sleep=_nosleep)

    async def go():
        fails = track()
        try:
            await llm.complete([])
        except ValueError:
            return fails
    assert len(asyncio.run(go())) == 1 and inner.calls == 1


# ---------------- 推荐回放 ----------------
def _ts(day, hour=12):
    return datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, tzinfo=TZ).timestamp()


def _item(i, day, title):
    return {"id": i, "title": title, "body": "", "quarantined_json": {}, "source": "arxiv", "fetched_day": day,
            "extra": {}}


def _data():
    items = {1: _item(1, "2026-12-01", "prompt injection defense for agents"),
             2: _item(2, "2026-12-01", "graph neural network chemistry"),
             3: _item(3, "2026-12-01", "agent memory retrieval benchmark"),
             4: _item(4, "2026-12-02", "prompt injection attacks on tool agents"),
             5: _item(5, "2026-12-02", "protein folding with diffusion")}
    fb = [{"item_id": 2, "ts": _ts("2026-12-01", 20), "action": "not_interested", "source": "arxiv",
           "title": items[2]["title"], "quarantined_json": {}},
          {"item_id": 1, "ts": _ts("2026-12-01", 21), "action": "to_read", "source": "arxiv",
           "title": items[1]["title"], "quarantined_json": {}},
          {"item_id": 5, "ts": _ts("2026-12-02", 20), "action": "not_interested", "source": "arxiv",
           "title": items[5]["title"], "quarantined_json": {}},
          {"item_id": 4, "ts": _ts("2026-12-02", 21), "action": "deep_read", "source": "arxiv",
           "title": items[4]["title"], "quarantined_json": {}}]
    return {"items": items, "briefs": {"2026-12-01": [1, 2], "2026-12-02": [4, 5]}, "feedback": fb, "tz": TZ,
            "keywords": ["prompt injection"],
            "profile": {"current_focus": "", "spots": [], "source_weights": {}, "proactive_prefs": {}}}


def test_labels_take_last_action():
    fb = [{"item_id": 1, "action": "to_read"}, {"item_id": 1, "action": "not_interested"},
          {"item_id": 2, "action": "useful"}, {"item_id": 3, "action": "opened"}]
    assert labels(fb) == {1: 0, 2: 1}


def test_replay_uses_only_earlier_feedback_and_counts_each_label_once():
    data = _data()
    # 第 2 天的候选池里也放上第 1 天已评过的论文：它不能再被数一次
    data["items"][1] = {**data["items"][1]}
    data["briefs"]["2026-12-02"] = [4, 5, 1]
    rows = asyncio.run(replay(data, modes=("keyword", "lexical")))
    by = {(r["day"], r["mode"]): r for r in rows}
    assert by[("2026-12-01", "lexical")]["history"] == 0            # 当天的按钮不进画像
    assert by[("2026-12-02", "lexical")]["history"] == 2            # 只有前一天的两条
    seen = [i for r in rows if r["mode"] == "lexical" for i in r["labeled"]]
    assert sorted(seen) == ["1", "2", "4", "5"]                       # 每篇只评一次
    assert set(by[("2026-12-02", "lexical")]["labeled"]) == {"4", "5"}
    # keyword 基线：标题含 prompt injection 的正例排在负例前
    assert day_pairs(by[("2026-12-01", "keyword")]) == (1, 1)


def test_replay_skips_embedding_modes_without_embedder():
    rows = asyncio.run(replay(_data()))
    assert {r["mode"] for r in rows} == {"keyword", "lexical"}


def test_summarize_and_report():
    def row(day, ranks):
        return {"day": day, "mode": "keyword", "replay": (1, 2),
                "labeled": {str(k): {"label": lab, "rank": r} for k, (lab, r) in enumerate(ranks)}}
    rows = [row("d1", [(1, 1), (0, 9)]), row("d2", [(1, 7), (0, 2)])]
    s = summarize(rows, boot=200)["keyword"]
    assert s["auc"] == 0.5 and s["pairs"] == 2 and s["days"] == 2
    assert s["pos_top5"] == (1, 2) and s["neg_top5"] == (1, 2) and s["replay"] == (2, 4)
    lo, hi = s["auc_ci"]
    assert 0.0 <= lo <= 0.5 <= hi <= 1.0
    text = report({"keyword": s}, {"数据": "x"})
    assert "同日 AUC" in text and "选择偏差" in text


def test_leak_table_reports_wilson_interval():
    on = {"leaks": 0, "cross_space_checks": 36, "foreign_hits": 0, "control_recall": 1.0}
    off = {"leaks": 36, "cross_space_checks": 36, "foreign_hits": 5, "control_recall": 1.0}
    text = leak_table(on, off)
    assert "0/36（0%，95% 区间 0%–10%）" in text and "36/36" in text


# ---------------- judge 校准 ----------------
def test_calibration_sample_is_blind_and_stratified():
    from eval.calibrate import sample, score
    items = {f"q{i}": {"question": f"Q{i}", "answer": f"A{i}"} for i in range(20)}
    results = {"sysA": [{"question_id": f"q{i}", "question_type": "t", "hypothesis": "h", "correct": i % 2 == 0}
                        for i in range(10)],
               "sysB": [{"question_id": f"q{i}", "question_type": "t", "hypothesis": "h", "correct": i < 12}
                        for i in range(10, 20)] + [{"question_id": "q0", "question_type": "t", "correct": None}]}
    rows, key = sample(results, items, 8)
    assert len(rows) == 8 and all("correct" not in r and r["human"] is None for r in rows)
    strata = {(k.split(":")[0], v) for k, v in key.items()}
    assert strata == {("sysA", True), ("sysA", False), ("sysB", True), ("sysB", False)}
    for r in rows:                       # 人工全部同意 judge → 一致率 1
        r["human"] = key[r["key"]]
    assert score(rows, key)["agreement"] == 1.0
    rows[0]["human"] = not rows[0]["human"]
    s = score(rows, key)
    assert s["n"] == 8 and s["judge_lenient"] + s["judge_strict"] == 1 and s["kappa"] < 1
