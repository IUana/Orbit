"""检索：Generative Agents 的 recency + importance + relevance 三项打分，relevance 里再加一点 FTS5 关键词信号。

- recency：0.995 ** 距上次被召回的小时数（论文的设定；GA 源码里是按访问顺序 0.99 ** 名次）。
- importance：写入时由模型打的 1–10 分。写入时打一次分，查询时就不用再调模型。
- relevance：余弦相似度 + 0.3 × 关键词分。关键词只当加分项，不扩大候选集（Mem0 v3 的做法）。
三项各自在候选集内 min-max 归一化到 [0, 1] 再加权，权重默认取 GA 源码里的 gw = [0.5, 3, 2]。
"""
from dataclasses import dataclass

import numpy as np

from ..clock import fmt_time
from .scope import GLOBAL, LABEL, SPACES, lead_of, quota, OTHER_GAP

KIND_LABEL = {"fact": "事实", "episode": "事件", "reflection": "归纳"}


@dataclass
class Weights:
    recency: float = 0.5
    relevance: float = 3.0
    importance: float = 2.0
    keyword: float = 0.3      # 关键词分在 relevance 里的权重；0 表示纯向量检索（消融用）


@dataclass
class Hit:
    id: int
    kind: str
    text: str
    created_at: float
    valid_from: float
    valid_to: float | None
    score: float
    parts: dict
    space: str = "study"


def _minmax(x: np.ndarray) -> np.ndarray:
    lo, hi = float(x.min()), float(x.max())
    return np.ones_like(x) if hi - lo < 1e-9 else (x - lo) / (hi - lo)


class Retriever:
    def __init__(self, store, embedder, clock, weights: Weights | None = None, decay_per_hour=0.995):
        self.store, self.embedder, self.clock = store, embedder, clock
        self.weights = weights or Weights()
        self.decay = decay_per_hour

    async def search(self, query, *, k=8, kinds=("fact", "episode", "reflection"), include_expired=False,
                     min_relevance=0.0, touch=True, log=True, kind_caps: dict | None = None,
                     spaces=None, via: str = "recall") -> list[Hit]:
        """kind_caps 限制某一层最多出现几条（比如召回里反思最多 2 条），名额让给下一名。
        spaces：只在这几边里找；默认全找。
        via：记进召回日志，区分每轮自动召回（recall）和模型自己调 memory_search（tool），D74 ⑦。"""
        spaces = tuple(spaces) if spaces is not None else None
        ids, matrix = self.store.vectors(kinds, include_expired, spaces=spaces)
        if not ids:
            if log:   # 空库也记一笔：召回命中率（D46）的分母要包含没命中的请求
                self.store.log_recall(query, [], spaces, via=via)
            return []
        rows, cos, kw_vec, score, hit = await self._score(query, ids, matrix, kinds, include_expired, spaces)
        order, used = [], {}
        for i in np.argsort(-score):
            if len(order) >= k:
                break
            if cos[i] < min_relevance and kw_vec[i] <= 0:
                continue
            kind = rows[i]["kind"]
            if kind_caps and kind in kind_caps and used.get(kind, 0) >= kind_caps[kind]:
                continue
            used[kind] = used.get(kind, 0) + 1
            order.append(i)
        hits = [hit(i) for i in order]
        if touch:
            self.store.touch([h.id for h in hits])
        if log:
            self._log(query, hits, spaces, via)
        return hits

    async def recall(self, query, *, k=8, kinds=("fact", "episode", "reflection"), min_relevance=0.0,
                     kind_caps: dict | None = None) -> tuple[list[Hit], str | None]:
        """每轮自动召回（D79）：先看这句话更像哪边的记忆，再按主次分名额。返回 (命中, 主边)。
        主边只由向量相似度决定，和最终排序用的重要度、新近度无关；不调模型（不变量 6）。"""
        ids, matrix = self.store.vectors(kinds, False)
        if not ids:
            self.store.log_recall(query, [], None)
            return [], None
        rows, cos, kw_vec, score, hit = await self._score(query, ids, matrix, kinds, False, None)
        side = [r.get("space") or "study" for r in rows]
        best = {s: max((float(cos[i]) for i in range(len(ids)) if side[i] == s), default=-1.0) for s in SPACES}
        lead = lead_of(best, min_relevance)
        left = quota(lead, k)
        order, used = [], {}
        for i in np.argsort(-score):
            if len(order) >= k:
                break
            s, kind = side[i], rows[i]["kind"]
            if cos[i] < min_relevance and kw_vec[i] <= 0:
                continue
            if lead in SPACES and s not in (lead, GLOBAL) and cos[i] < best[lead] - OTHER_GAP and kw_vec[i] <= 0:
                continue                         # 次要的一边要足够相关才占名额
            slot = "main" if lead in SPACES and s in (lead, GLOBAL) else s
            if left.get(slot, 0) <= 0 or (kind_caps and used.get(kind, 0) >= kind_caps.get(kind, k)):
                continue
            left[slot] -= 1
            used[kind] = used.get(kind, 0) + 1
            order.append(i)
        hits = [hit(i) for i in order]
        self.store.touch([h.id for h in hits])
        self._log(query, hits, None, "recall", lead)
        return hits, lead

    def _log(self, query, hits, spaces, via, lead=None):
        self.store.log_recall(query, [{"id": h.id, "kind": h.kind, "text": h.text[:200], "space": h.space,
                                       "score": round(h.score, 3), **{k2: round(v, 3) for k2, v in h.parts.items()}}
                                      for h in hits], spaces, via=via, lead=lead)

    async def _score(self, query, ids, matrix, kinds, include_expired, spaces):
        qv = (await self.embedder.embed([query]))[0]
        cos = matrix @ qv
        kw = self.store.keyword(query, kinds, include_expired, spaces=spaces) if self.weights.keyword else {}
        kw_vec = np.array([kw.get(i, 0.0) for i in ids], dtype=np.float32)
        rows = self.store.rows(ids)
        now = self.clock.time()
        hours = np.array([(now - r["last_access"]) / 3600 for r in rows], dtype=np.float32)
        recency = self.decay ** np.maximum(hours, 0)
        importance = np.array([r["importance"] / 10 for r in rows], dtype=np.float32)
        relevance = cos + self.weights.keyword * kw_vec
        w = self.weights
        score = w.recency * _minmax(recency) + w.relevance * _minmax(relevance) + w.importance * _minmax(importance)

        def hit(i) -> Hit:
            r = rows[i]
            return Hit(r["id"], r["kind"], r["text"], r["created_at"], r["valid_from"], r["valid_to"], float(score[i]),
                       {"recency": float(recency[i]), "relevance": float(cos[i]), "keyword": float(kw_vec[i]),
                        "importance": float(r["importance"])}, r.get("space") or "study")
        return rows, cos, kw_vec, score, hit


def render_hits(hits: list[Hit]) -> str:
    """一行一条，带编号、层和日期。日期对时间推理题很关键：模型要知道这条记忆是什么时候的。"""
    lines = []
    for h in hits:
        tag = f"[{h.kind[0]}{h.id} {KIND_LABEL[h.kind]} {fmt_time(h.valid_from, with_time=False)}"
        if h.valid_to:
            tag += f"，已于 {fmt_time(h.valid_to, with_time=False)} 失效"
        lines.append(f"- {tag}] {h.text}")
    return "\n".join(lines)


def render_by_side(hits: list[Hit], lead: str | None) -> str:
    """分成学习 / 生活 / 通用几组给模型看，主边在前：它能看出每条属于哪边（D79）。"""
    first = [lead] if lead in SPACES else []
    order = first + [s for s in (*SPACES, GLOBAL) if s not in first]
    return "\n".join(f"【{LABEL[s]}记忆】\n{render_hits(mine)}" for s in order if (mine := [h for h in hits if h.space == s]))
