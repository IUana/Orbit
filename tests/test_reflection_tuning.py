"""反思过量修复（2026-12-07）的回归测试。

真实数据：10 次反思、次次顶格 9 条；86/90 条引用旧反思；召回结果里反思占 49%、事实只占 11%。
"""
import asyncio

from helpers import Router, make_memory


def _add(memory, kind, texts, importance=5):
    async def run():
        vecs = await memory.embedder.embed(texts)
        return [memory.store.add(kind, t, vec=v, importance=importance) for t, v in zip(texts, vecs)]
    return asyncio.run(run())


def test_nightly_needs_enough_importance_and_new_memories(tmp_path):
    router = Router(questions=[{"questions": []}] * 5)
    memory, _ = make_memory(tmp_path, router)
    _add(memory, "fact", [f"用户今天学了第{i}个知识点" for i in range(6)])

    memory.store.kv_set("importance_since_reflect", 20.0)   # 以前 >0 就跑；现在不到 60 不跑
    asyncio.run(memory.nightly())
    assert router.calls["questions"] == []

    memory.store.kv_set("importance_since_reflect", 80.0)
    asyncio.run(memory.nightly())
    assert len(router.calls["questions"]) == 1
    assert memory.store.kv_get("importance_since_reflect") == 0.0

    # 没有新记忆：即使累加器够，也不再对同一批材料反思
    memory.store.kv_set("importance_since_reflect", 80.0)
    asyncio.run(memory.nightly())
    assert len(router.calls["questions"]) == 1
    assert memory.store.kv_get("importance_since_reflect") == 80.0   # 没跑就不清零，攒着下次用


def test_only_new_memories_are_used_and_manual_reflect_needs_one(tmp_path):
    router = Router(questions=[{"questions": []}, {"questions": []}])
    memory, _ = make_memory(tmp_path, router)
    _add(memory, "fact", [f"旧材料{i}" for i in range(6)])
    asyncio.run(memory.reflect())
    _add(memory, "episode", ["用户今天第一次跑通了注入评测"])
    assert asyncio.run(memory.reflect()) == []                        # 自动触发要 5 条新内容
    assert len(router.calls["questions"]) == 1
    asyncio.run(memory.reflect(force=True))                           # 手动 /reflect 有 1 条就跑
    prompt = router.calls["questions"][1][0]["content"]
    assert "注入评测" in prompt and "旧材料" not in prompt


def test_evidence_rules_cap_dedup_and_importance(tmp_path):
    existing = "用户习惯先写测试再改记忆模块"
    router = Router(
        questions=[{"questions": ["q1", "q2", "q3"]}],
        insights=[
            # q1：命中给出的列表时，下标 0.. 是事实 / 事件，末尾才是旧归纳
            lambda msgs: {"insights": [
                {"text": "只靠旧归纳推出来的结论", "evidence": [_last(msgs)], "importance": 9},
                {"text": existing, "evidence": [0], "importance": 9},                    # 和已有归纳重复
            ]},
            {"insights": [{"text": "用户在截止日前一天集中推进评测", "evidence": [0, 1], "importance": 10},
                          {"text": "用户倾向用离线假数据先验证管线", "evidence": [1], "importance": 3}]},
            {"insights": [{"text": "第三个问题的洞察", "evidence": [0]},
                          {"text": "超过上限的第四条", "evidence": [0]}]},
        ],
    )
    memory, _ = make_memory(tmp_path, router)
    _add(memory, "reflection", [existing], importance=8)
    _add(memory, "fact", [f"用户本周第{i}次推进评测" for i in range(6)])
    memory.store.kv_set("reflect_cursor", 0)

    ids = asyncio.run(memory.reflect())
    texts = [memory.store.get(i)["text"] for i in ids]
    assert "只靠旧归纳推出来的结论" not in texts       # 证据里没有事实 / 事件
    reasons = [e["reason"] for e in memory.store.events(50) if e["op"] == "NOOP"]
    assert "只引用了旧归纳，没有原始记录作证据" in reasons and "与已有洞察重复" in reasons
    assert existing not in texts                       # 去重
    assert len(ids) == 3 and "超过上限的第四条" not in texts
    imps = {memory.store.get(i)["text"]: memory.store.get(i)["importance"] for i in ids}
    assert imps["用户在截止日前一天集中推进评测"] == 7   # 封顶
    assert imps["用户倾向用离线假数据先验证管线"] == 3
    # 洞察的证据列表里，旧归纳最多 2 条
    prompt = router.calls["insights"][0][0]["content"]
    assert prompt.count("[归纳]") <= 3 and "[事实]" in prompt   # 说明文字里出现 1 次 + 最多 2 条


def _last(msgs):
    lines = [ln for ln in msgs[0]["content"].splitlines() if ln[:1].isdigit()]
    return int(lines[-1].split(".", 1)[0])


def test_recall_caps_reflections(tmp_path):
    memory, _ = make_memory(tmp_path)
    _add(memory, "reflection", [f"用户的评测习惯归纳{i}" for i in range(6)], importance=9)
    _add(memory, "fact", ["用户的评测用 Inspect AI", "用户的评测截止 1 月 10 日"], importance=5)
    block = asyncio.run(memory.recall("用户的评测"))
    assert block.count(" 归纳 ") <= 2
    assert "Inspect AI" in block and "1 月 10 日" in block


def test_cursor_bootstraps_from_last_reflection_on_existing_db(tmp_path):
    router = Router(questions=[{"questions": []}])
    memory, clock = make_memory(tmp_path, router)
    _add(memory, "fact", [f"早就归纳过的旧事实{i}" for i in range(6)])
    clock.advance(minutes=1)
    _add(memory, "reflection", ["一条旧归纳"])
    clock.advance(minutes=1)
    _add(memory, "fact", [f"升级之后的新事实{i}" for i in range(5)])
    assert memory.store.kv_get("reflect_cursor", None) is None        # 老库没有游标
    asyncio.run(memory.reflect())
    prompt = router.calls["questions"][0][0]["content"]
    assert "升级之后的新事实" in prompt and "早就归纳过的旧事实" not in prompt
