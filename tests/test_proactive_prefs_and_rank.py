"""#2 proactive_prefs 核心块与 #6 rank.py 向量兴趣中心离线测试。"""
import asyncio
import numpy as np

from myagent.extensions.papers.rank import rank_news, rank_papers_async
from myagent.personal.memory.embed import HashEmbedder
from myagent.personal.profile import parse_proactive_prefs
from helpers import make_gateway, make_memory


class SemanticStubEmbedder:
    """确定性语义桩：模拟真实语义模型（词面不重合，但同主题的向量夹角很小）。"""

    async def embed(self, texts: list[str]) -> np.ndarray:
        out = []
        for t in texts:
            low = t.lower()
            v = np.zeros(4, dtype=np.float32)
            # 维度 0：隐私抽取 / 记忆化方向（涵盖不同词面表达）
            if any(w in low for w in ("privacy", "memoriz", "leakage", "unlearning", "pii")):
                v[0] += 1.0
            # 维度 1：评测 / 基准方向
            if any(w in low for w in ("eval", "benchmark", "grading")):
                v[1] += 1.0
            # 维度 2：不感兴趣方向（区块链 / 加密货币）
            if any(w in low for w in ("blockchain", "crypto", "smart contract", "区块链")):
                v[2] += 1.0
            # 维度 3：通用保底维度
            if np.linalg.norm(v) == 0:
                v[3] = 1.0
            v = v / np.linalg.norm(v)
            out.append(v)
        return np.vstack(out)


class BrokenEmbedder:
    async def embed(self, texts: list[str]) -> np.ndarray:
        raise RuntimeError("embedding service unreachable")


def test_proactive_prefs_parsing_and_profile_commands(tmp_path):
    raw = (
        "关注主题：PII Extraction, Model Memorization、LLM Eval（2026-10-25）\n"
        "屏蔽主题：区块链; 硬件侧信道（2026-10-25）\n"
        "早报偏好：重点写实验结论和可复用方法（2026-10-25）\n"
        "打扰节奏：晚间复习最多 2 题（2026-10-25）\n"
    )
    parsed = parse_proactive_prefs(raw)
    assert parsed["focus_topics"] == ["PII Extraction", "Model Memorization", "LLM Eval"]
    assert parsed["mute_topics"] == ["区块链", "硬件侧信道"]
    assert parsed["brief_style"] == ["重点写实验结论和可复用方法"]
    assert parsed["cadence"] == ["晚间复习最多 2 题"]

    gw, _, memory, _, _ = make_gateway(tmp_path, [])
    msg = asyncio.run(gw.command("/profile add pref 屏蔽主题：量子密码, 区块链"))
    assert "proactive_prefs 第 1 条" in msg
    shown = asyncio.run(gw.command("/profile"))
    assert "[proactive_prefs]" in shown
    assert "屏蔽主题：量子密码, 区块链" in shown

    # USER_SEED.md 支持 ## proactive_prefs 段落
    seed = gw.cfg.home / "USER_SEED.md"
    seed.write_text("## proactive_prefs\n- 关注主题：Agent Security, RSI\n", encoding="utf-8")
    res = asyncio.run(gw.command("/profile import --apply"))
    assert "proactive_prefs" in res
    final_prefs = parse_proactive_prefs(memory.store.block("proactive_prefs")["value"])
    assert "Agent Security" in final_prefs["focus_topics"]
    assert "区块链" in final_prefs["mute_topics"]


def test_rank_papers_async_three_modes_and_vector_centroid(tmp_path):
    memory, clock = make_memory(tmp_path)
    store = memory.store
    store.set_block("current_focus", "研究大模型训练数据隐私泄露与记忆化评测", actor="user")
    store.set_block(
        "proactive_prefs",
        "关注主题：privacy, unlearning\n屏蔽主题：blockchain",
        actor="user",
    )

    # 造两条历史反馈：一条 deep_read（隐私方向），一条 not_interested（区块链方向）
    pos_id = store.upsert_item(
        source="arxiv", ext_id="hist-pos", url="https://arxiv.org/abs/0001",
        title="Training Data Leakage and Unlearning in LLMs",
        published=clock.time() - 86400,
        quarantined_json={"summary": "Systematic analysis of privacy leakage and memorization."},
        fetched_at=clock.time() - 86400,
    )
    neg_id = store.upsert_item(
        source="arxiv", ext_id="hist-neg", url="https://arxiv.org/abs/0002",
        title="Smart Contract Auditing on Crypto Ledger",
        published=clock.time() - 86400,
        quarantined_json={"summary": "Crypto protocol verification."},
        fetched_at=clock.time() - 86400,
    )
    store.record_feedback(pos_id, "deep_read")
    store.record_feedback(neg_id, "not_interested")

    # 3 篇候选论文：
    # A：标题命中安全关键词 "prompt injection"，但也命中屏蔽主题 "blockchain"
    # B：不含默认关键词，但语义完全贴合正兴趣中心（privacy / unlearning）
    # C：贴合负兴趣中心（smart contract / crypto）
    candidates = [
        {
            "id": 101,
            "title": "Prompt Injection Defense for Blockchain Wallets",
            "quarantined_json": {"summary": "Defending prompt injection in blockchain agents."},
            "published": clock.time(),
            "extra": {"categories": ["cs.CR"]},
        },
        {
            "id": 102,
            "title": "Selective Unlearning to Mitigate Privacy Leakage",
            "quarantined_json": {"summary": "Reducing memorization risk via targeted unlearning."},
            "published": clock.time() - 10,
            "extra": {"categories": ["cs.LG"]},
        },
        {
            "id": 103,
            "title": "Crypto Smart Contract Fuzzing at Scale",
            "quarantined_json": {"summary": "Automated crypto smart contract vulnerability discovery."},
            "published": clock.time() - 20,
            "extra": {"categories": ["cs.CR"]},
        },
    ]

    # 1. 纯关键词模式：命中 prompt injection 的 A 排第一
    kw_ranked = asyncio.run(rank_papers_async(
        candidates, store=store, embedder=SemanticStubEmbedder(),
        security_keywords=["prompt injection"], mode="keyword",
    ))
    assert kw_ranked[0]["id"] == 101
    assert kw_ranked[0]["vector_score"] == 0.0

    # 2. 混合模式（hybrid）：B 靠关注主题 + 正向量中心登顶；A 因屏蔽主题被强降权；C 的向量分为负
    hyb_ranked = asyncio.run(rank_papers_async(
        candidates, store=store, embedder=SemanticStubEmbedder(),
        security_keywords=["prompt injection"], mode="hybrid",
    ))
    by_id = {p["id"]: p for p in hyb_ranked}
    assert hyb_ranked[0]["id"] == 102
    assert by_id[102]["vector_score"] > 2.0
    assert by_id[101]["pref_score"] <= -6.0
    assert by_id[103]["vector_score"] < -1.0


def test_rank_papers_async_graceful_fallback_and_news_prefs(tmp_path):
    memory, clock = make_memory(tmp_path)
    store = memory.store
    store.set_block("proactive_prefs", "关注主题：Agent Eval\n屏蔽主题：NFT", actor="user")

    papers = [
        {"id": 1, "title": "Agent Eval Harness", "quarantined_json": {"summary": "Eval."}, "published": clock.time()},
        {"id": 2, "title": "NFT Marketplace Update", "quarantined_json": {"summary": "NFT."}, "published": clock.time()},
    ]
    ranked = asyncio.run(rank_papers_async(
        papers, store=store, embedder=BrokenEmbedder(), security_keywords=[], mode="hybrid"
    ))
    assert ranked[0]["id"] == 1
    assert all(p["vector_score"] == 0.0 for p in ranked)

    # HashEmbedder 也能无报错运行
    ranked_hash = asyncio.run(rank_papers_async(
        papers, store=store, embedder=HashEmbedder(), security_keywords=[], mode="hybrid"
    ))
    assert ranked_hash[0]["id"] == 1

    news = [
        {"id": 10, "source": "rss", "url": "https://a.com/1", "title": "NFT news today", "published": clock.time()},
        {"id": 11, "source": "rss", "url": "https://b.com/2", "title": "New Agent Eval framework", "published": clock.time()},
    ]
    ranked_news = rank_news(news, store=store)
    assert ranked_news[0]["id"] == 11
    assert ranked_news[1]["pref_score"] < 0
