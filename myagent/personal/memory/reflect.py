"""Reflections 层：Generative Agents 的 reflection（arXiv:2304.03442 §4.2，源码 reverie/.../reflect.py）。

流程沿用原版：最近的记忆 → 提高层问题（focal points）→ 每个问题检索相关记忆 → 写出带证据编号的洞察。
洞察作为 kind=reflection 存回去，以后也能被检索。

2026-12-07 收紧（真实数据：10 次反思次次顶格 9 条，86/90 条引用旧反思，召回结果里反思占 49%、事实只占 11%）：
1. 只拿“上次反思之后新增”的事实 / 事件提问题（游标是记忆 id），新内容不足 min_new 条就不反思。
   原版用最近 100 条，个人助理每天只新增几条，于是天天对着同一批材料问同样的问题。
2. 证据检索以事实和事件为主，旧反思最多带 max_reflection_evidence 条；每条洞察至少引用一条事实或事件，
   否则丢弃——防止“反思引用反思”越飘越远。
3. 每次最多 max_total 条，允许一条都不写；prompt 明确给“没有新规律就输出空列表”的出口。
4. 去重阈值从 0.92 降到 0.85（在实际 embedding 上，换个说法的重复在 0.80–0.88 之间）。
5. 重要度封顶 max_importance：模型给自己的归纳打 8–9 分，会在召回打分里压过事实。
"""
import logging
from collections import Counter

import numpy as np

from ...llm import parse_json
from ...session import OUTSIDE
from . import denials
from .scope import GLOBAL
from .write_filter import log_blocked

log = logging.getLogger("myagent.memory.reflect")

QUESTIONS_PROMPT = """下面是关于用户的 {n} 条新记忆（上次归纳之后才出现的）。只根据这些内容，提出最多 3 个关于用户最值得回答的高层问题，
例如学习习惯、反复出现的困难、目标或兴趣的变化。如果这些新记忆里看不出值得归纳的新规律，输出空列表。

{statements}

只输出 JSON：{{"questions": ["..."]}}"""

INSIGHTS_PROMPT = """问题：{question}

下面是编号的相关记忆（[事实] [事件] 是原始记录，[归纳] 是以前写过的结论）：
{statements}

根据这些记忆，写出最多 2 条关于用户的高层洞察：要归纳出单条记忆里没有直接写出的新规律，不要复述，也不要换个说法重复 [归纳] 里已有的结论。
每条注明依据的编号，依据里必须至少有一条 [事实] 或 [事件]。没有新规律就输出空列表。
只输出 JSON：{{"insights": [{{"text": "...", "evidence": [0, 3], "importance": 6}}]}}"""

KIND_TAG = {"fact": "事实", "episode": "事件", "reflection": "归纳"}


def new_memories(store, since_id: int = 0, *, limit: int = 60) -> list[dict]:
    """上次反思之后新增的事实和事件（按 id 游标，id 单调递增，不受时区和时钟影响）。"""
    return [m for m in store.select(("fact", "episode"), limit=limit) if m["id"] > since_id]


async def reflect(llm, store, retriever, embedder, *, since_id: int = 0, min_new: int = 5, n_recent: int = 60,
                  per_question: int = 10, max_reflection_evidence: int = 2, max_total: int = 3,
                  dedup_threshold: float = 0.85, max_importance: int = 7) -> list[int]:
    recent = new_memories(store, since_id, limit=n_recent)
    if len(recent) < min_new:
        return []
    statements = "\n".join(f"- {m['text']}" for m in reversed(recent))
    raw = await llm.complete([{"role": "user", "content": QUESTIONS_PROMPT.format(n=len(recent), statements=statements)}],
                             json_mode=True)
    questions = [q for q in parse_json(raw).get("questions", []) if str(q).strip()][:3]
    existing_ids, existing = store.vectors(("reflection",))
    new_ids: list[int] = []
    for q in questions:
        if len(new_ids) >= max_total:
            break
        hits = await retriever.search(q, k=per_question, kinds=("fact", "episode"), log=False)
        if max_reflection_evidence:
            hits += await retriever.search(q, k=max_reflection_evidence, kinds=("reflection",), log=False)
        if not hits:
            continue
        listing = "\n".join(f"{i}. [{KIND_TAG[h.kind]}{f'，{OUTSIDE}' if h.tainted else ''}] {h.text}" for i, h in enumerate(hits))
        raw = await llm.complete([{"role": "user", "content": INSIGHTS_PROMPT.format(question=q, statements=listing)}],
                                 json_mode=True)
        for ins in parse_json(raw).get("insights", [])[:2]:
            if len(new_ids) >= max_total:
                break
            text = str(ins.get("text", "")).strip()
            cited = [hits[i] for i in ins.get("evidence", []) if isinstance(i, int) and 0 <= i < len(hits)]
            if not text or not cited:
                continue
            if not any(h.kind in ("fact", "episode") for h in cited):
                store.log("NOOP", None, None, text, "reflection", "只引用了旧归纳，没有原始记录作证据")
                continue
            blocked = store.check_write(text)
            if blocked:
                store.log_blocked("BLOCKED", text, blocked, actor="reflection")
                log_blocked(text, reason=blocked, where="reflect", logger=log)
                continue
            vec = (await embedder.embed([text]))[0]
            if denials.check(store, text, vec, actor="reflection"):    # D74 ⑥：用户否认过的推断换个说法也不再写
                continue
            if existing is not None and len(existing_ids) and float(np.max(existing @ vec)) > dedup_threshold:
                store.log("NOOP", None, None, text, "reflection", "与已有洞察重复")
                continue
            try:
                importance = min(max_importance, max(1, int(ins.get("importance", 6))))
            except (TypeError, ValueError):
                importance = 6
            # 归纳跟着证据走：哪边的证据多就算哪边，两边一样多就是通用（D40 / D79）
            top = Counter(h.space for h in cited if h.kind in ("fact", "episode")).most_common(2)
            space = GLOBAL if len(top) > 1 and top[0][1] == top[1][1] else top[0][0]
            mem_id = store.add("reflection", text, importance=importance, vec=vec, evidence=[h.id for h in cited],
                               source={"origin": "agent", "via": "reflection", "question": q,
                                       **({"tainted": True} if any(h.tainted for h in cited) else {})}, actor="reflection",
                               space=space)
            new_ids.append(mem_id)
            existing_ids, existing = store.vectors(("reflection",))
    return new_ids
