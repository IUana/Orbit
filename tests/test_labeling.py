"""D74 A3：论文标注页（抽样、标注、撤回、统计）、标注集评测、G2 评测集导出。全部离线。"""
import asyncio
import json
import random

import pytest

from helpers import make_gateway, make_memory
from myagent.personal import goals
from myagent.personal.daily import labeling
from myagent.personal.daily.rank import score_paper
from myagent.personal.memory.embed import HashEmbedder

KW = ["privacy", "membership inference", "jailbreak"]
LIKED = ["membership inference privacy attack", "privacy leakage of training data", "differential privacy audit"]
DISLIKED = ["robot cooking", "graph neural network chemistry", "speech recognition benchmark"]


def _pool(store, key, title, abstract, *, pushed=None):
    with store.db:
        store.db.execute("INSERT INTO venue_papers(key, venue, year, track, title, norm_title, url, abstract, authors,"
                         " first_seen, pushed_day) VALUES (?, 'CCS', 2025, '', ?, ?, ?, ?, '', 0, ?)",
                         (key, title, title.lower(), f"https://example.org/{key}", abstract, pushed))


def _seed(store, n=30):
    """一半像用户喜欢的方向，一半不像；另有推过的、没摘要的各一篇（都不该进候选）。"""
    for i in range(n):
        topic = (LIKED if i % 2 == 0 else DISLIKED)[i % 3]
        _pool(store, f"p{i:02d}", f"Paper {i} on {topic}", f"We study {topic} in depth. Variant {i}.")
    _pool(store, "pushed", "Pushed privacy paper", "privacy attack", pushed="2026-12-10")
    _pool(store, "noabs", "Title only privacy paper", "")


def _feedback(store, clock):
    """画像里的按钮反馈：对隐私方向的正反馈若干。"""
    for i, t in enumerate(LIKED):
        iid = store.upsert_item("venue", f"fb{i}", "", f"Old paper about {t}", clock.time(), {"summary": t})
        store.record_feedback(iid, "to_read")


def test_feedback_agg_sum_is_legacy_control():
    item = {"id": 1, "title": "privacy attack", "body": "membership inference privacy attack"}
    fb = [{"item_id": 9, "action": "to_read", "title": "privacy attack study", "quarantined_json": {}}] * 10
    mean = score_paper(item, feedback_rows=fb, security_keywords=KW, mode="lexical")
    total = score_paper(item, feedback_rows=fb, security_keywords=KW, mode="lexical", feedback_agg="sum")
    # 取平均时这一项最多 ±3；旧的累加公式会随反馈条数线性涨
    assert mean["lexical_score"] <= 3.0
    assert total["lexical_score"] == pytest.approx(mean["lexical_score"] * 10)


def test_batch_half_random_half_pooled_and_shuffled(tmp_path):
    memory, clock = make_memory(tmp_path)
    store = memory.store
    _seed(store)
    _feedback(store, clock)
    batch = asyncio.run(labeling.make_batch(store, clock, keywords=KW, embedder=HashEmbedder(), rng=random.Random(1)))
    keys = [it["key"] for it in batch["items"]]
    origins = [it["origin"] for it in batch["items"]]
    assert len(keys) == labeling.BATCH_SIZE == len(set(keys))
    assert "pushed" not in keys and "noabs" not in keys
    assert origins.count("random") == labeling.BATCH_SIZE // 2
    pooled = {o.split(":")[1] for o in origins if o.startswith("pool:")}
    assert pooled == set(labeling.POOL_MODES)       # 五种排序都贡献了前列
    assert origins != sorted(origins)               # 组内打乱，看顺序猜不出来源
    # 没有向量模型时只用三种词面排序
    store.kv_set(labeling.BATCH_KEY, None)
    b2 = asyncio.run(labeling.make_batch(store, clock, keywords=KW, embedder=None, rng=random.Random(2)))
    assert {it["origin"] for it in b2["items"]} - {"random"} <= {"pool:keyword", "pool:lexical_sum", "pool:lexical"}


def test_label_undo_stats_and_goal_label(tmp_path):
    memory, clock = make_memory(tmp_path)
    store = memory.store
    _seed(store, 6)
    asyncio.run(labeling.make_batch(store, clock, keywords=KW, size=4, rng=random.Random(0)))
    cur = labeling.current(store)
    assert cur["done"] == 0 and cur["total"] == 4 and cur["item"]["abstract"]
    with pytest.raises(ValueError):
        labeling.label(store, clock, "p99", "yes")              # 不在这组里
    with pytest.raises(ValueError):
        labeling.label(store, clock, cur["item"]["key"], "maybe")
    res = goals.propose(store, clock, template="research", title="隐私攻击", keywords=["privacy"], focus="novelty")
    gid = goals.commit(store, clock, res["preview_id"])["id"]
    first = cur["item"]["key"]
    labeling.label(store, clock, first, "yes", goal_id=gid, goal_label="alert")
    assert labeling.current(store)["item"]["key"] != first
    second = labeling.current(store)["item"]["key"]
    clock.advance(seconds=5)
    labeling.label(store, clock, second, "no")
    st = labeling.stats(store)
    assert (st["yes"], st["no"], st["ready"]) == (1, 1, False)
    assert st["goals"] == {gid: 1}
    assert labeling.undo_last(store) == second
    assert labeling.current(store)["item"]["key"] == second
    assert labeling.stats(store)["no"] == 0


def test_labels_never_reach_the_profile(tmp_path):
    """不变：排序读不到标注表；标注论文后来被推送、点过的按钮在评测画像里剔掉。"""
    memory, clock = make_memory(tmp_path)
    store = memory.store
    _seed(store, 10)
    _feedback(store, clock)
    papers = labeling.candidates(store)
    before = asyncio.run(labeling.rank_keys(store, papers, "lexical", keywords=KW))
    asyncio.run(labeling.make_batch(store, clock, keywords=KW, size=10, rng=random.Random(0)))
    for it in store.kv_get(labeling.BATCH_KEY)["items"]:
        labeling.label(store, clock, it["key"], "no")
    after = asyncio.run(labeling.rank_keys(store, papers, "lexical", keywords=KW))
    assert before == after
    # p00 后来被推送、用户点了“不感兴趣”：线上画像里有，评测画像里没有
    iid = store.upsert_item("venue", "p00", "", "Paper 0", clock.time(), {"summary": "x"})
    with store.db:
        store.db.execute("UPDATE venue_papers SET item_id = ? WHERE key = 'p00'", (iid,))
    store.record_feedback(iid, "not_interested")
    assert any(f["item_id"] == iid for f in labeling.profile_feedback(store))
    assert not any(f["item_id"] == iid for f in labeling.profile_feedback(store, exclude_keys={"p00"}))


def test_evaluate_reports_auc_and_threshold(tmp_path):
    memory, clock = make_memory(tmp_path)
    store = memory.store
    _seed(store, 20)
    _feedback(store, clock)
    asyncio.run(labeling.make_batch(store, clock, keywords=KW, size=20, rng=random.Random(3)))
    for it in store.kv_get(labeling.BATCH_KEY)["items"]:
        liked = int(it["key"][1:]) % 2 == 0
        labeling.label(store, clock, it["key"], "yes" if liked else "no")
    res = asyncio.run(labeling.evaluate(store, keywords=KW, embedder=HashEmbedder(), boot=200))
    assert (res["n_yes"], res["n_no"], res["ready"]) == (10, 10, False)
    assert set(res["modes"]) == set(labeling.POOL_MODES)
    lex = res["modes"]["lexical"]["all"]
    assert lex["auc"] > 0.8 and lex["ci"][0] <= lex["auc"] <= lex["ci"][1]
    assert res["random_yes"] + res["random_no"] == 10
    text = labeling.report(res)
    assert "样本不足" in text and "旧累加公式" in text
    assert labeling.auc([0, 1], [2, 3]) == 1.0 and labeling.auc([], [1]) is None


def test_goal_cases_match_goal_tracking_format(tmp_path):
    from eval.goal_tracking import paper_inputs, predicted_class
    memory, clock = make_memory(tmp_path)
    store = memory.store
    _seed(store, 4)
    res = goals.propose(store, clock, template="research", title="隐私攻击", keywords=["privacy"], focus="novelty")
    gid = goals.commit(store, clock, res["preview_id"])["id"]
    asyncio.run(labeling.make_batch(store, clock, keywords=KW, size=4, rng=random.Random(0)))
    key = labeling.current(store)["item"]["key"]
    labeling.label(store, clock, key, "yes", goal_id=gid, goal_label="digest")
    cases = labeling.goal_cases(store, tmp_path / "vault")
    assert len(cases) == 1 and cases[0]["gold"] == "digest" and cases[0]["card"]["problem"] == "隐私攻击"
    card, premises, paper = paper_inputs(cases[0])
    assert paper["abstract"] and predicted_class(cases[0], {"relation": "unrelated", "premises": []}) == "unrelated"
    json.dumps(cases, ensure_ascii=False)


def test_gateway_labels_request(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [])
    _seed(memory.store, 6)

    def req(msg):
        return asyncio.run(gw.labels_request(msg))
    ov = req({"type": "labels_overview", "req": 1})
    assert ov["req"] == 1 and ov["item"] is None and ov["pool"] == 6
    ov = req({"type": "labels_batch"})
    assert ov["total"] == 6 and ov["item"]
    ov = req({"type": "labels_set", "key": ov["item"]["key"], "interest": "skip"})
    assert ov["done"] == 1 and ov["stats"]["skip"] == 1
    assert req({"type": "labels_set", "key": "nope", "interest": "yes"})["type"] == "error"
    assert req({"type": "labels_undo"})["done"] == 0
    gw.cfg.modules = {"ledger"}
    assert req({"type": "labels_overview"})["type"] == "error"


def test_eval_cli_reads_a_snapshot_not_the_real_db(tmp_path):
    from eval.recommend import run_labels
    memory, clock = make_memory(tmp_path)
    store = memory.store
    _seed(store, 6)
    asyncio.run(labeling.make_batch(store, clock, keywords=KW, size=6, rng=random.Random(0)))
    for it in store.kv_get(labeling.BATCH_KEY)["items"]:
        labeling.label(store, clock, it["key"], "yes" if int(it["key"][1:]) % 2 == 0 else "no")
    db = tmp_path / "memory.db"
    before = db.stat().st_mtime_ns
    out = tmp_path / "runs"
    out.mkdir()
    text = run_labels(db, tmp_path / "home", None, out)
    assert "样本不足" in text and "只用向量" not in text      # 没有向量模型就只比三种词面排序
    assert db.stat().st_mtime_ns == before
    assert len(list(out.glob("labels-*.md"))) == 1
