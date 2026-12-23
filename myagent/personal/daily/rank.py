"""确定性重排器（D13 / D14 / D15 + #2 proactive_prefs + #6 向量兴趣中心）。

排序逻辑全部由代码确定性计算，支持 W8 三组离线消融评测：
- mode="keyword"：纯关键词基线（keyword_score）
- mode="lexical"：关键词 + 词面画像（current_focus、spots、feedback、source_weights、proactive_prefs）
- mode="hybrid"：在 lexical 基础上叠加动态语义兴趣向量（正兴趣中心 - 负兴趣中心）

无 embedder 或向量调用异常时自动平滑降级为 lexical，绝不阻塞早报生成。
"""
import logging
import urllib.parse

import numpy as np

from ..memory.text import tokens
from ..profile import parse_proactive_prefs
from ..review_filter import filter_reviewable
from .sources import DEFAULT_SECURITY_KEYWORDS
from .sources.arxiv import match_keywords

log = logging.getLogger("myagent.daily.rank")


def _item_text(item: dict) -> str:
    q = item.get("quarantined_json") or {}
    if not isinstance(q, dict):
        q = {}
    parts = [
        str(item.get("title") or ""),
        str(q.get("summary") or ""),
        str(item.get("body") or ""),
    ]
    return "\n".join(p for p in parts if p)


def _token_set(text: str) -> set[str]:
    return {t for t in tokens(text) if len(t) >= 2}


def _match_topic(topic: str, text: str, text_lower: str, item_toks: set[str]) -> bool:
    t = str(topic or "").strip()
    if not t:
        return False
    t_low = t.lower()
    if t_low.isascii() and " " not in t_low:
        return bool(match_keywords(text, [t_low]))
    if t_low in text_lower:
        return True
    t_toks = _token_set(t)
    return bool(t_toks and t_toks.issubset(item_toks))


def _load_profile_from_store(store) -> tuple[str, list[dict], list[dict], dict[str, float]]:
    block = store.block("current_focus")
    current_focus = block["value"] if block else ""
    # 路径里的占位知识点（path 为空）不算兴趣画像（D77 ④）
    spots = filter_reviewable([dict(r) for r in store.db.execute(
        "SELECT id, title, level, due, importance FROM spots WHERE path IS NOT NULL")])
    if not spots:
        # 兼容阶段回退 concepts 时同样过滤脏条目，避免运维词干扰论文打分
        spots = filter_reviewable(
            [
                {"title": r["name"], "level": round(float(r["mastery"]) * 3, 2), "mastery": float(r["mastery"])}
                for r in store.db.execute("SELECT name, mastery FROM concepts")
            ]
        )
    feedback_rows = store.list_feedback(limit=200)
    source_weights = store.all_source_weights()
    return current_focus, spots, feedback_rows, source_weights


def _load_prefs_from_store(store) -> dict[str, list[str]]:
    block = store.block("proactive_prefs")
    return parse_proactive_prefs(block["value"] if block else "")


def score_paper(
    item: dict,
    *,
    current_focus: str = "",
    spots: list[dict] | None = None,
    feedback_rows: list[dict] | None = None,
    source_weights: dict[str, float] | None = None,
    security_keywords: list[str] | None = None,
    proactive_prefs: dict[str, list[str]] | None = None,
    vector_score: float = 0.0,
    mode: str = "hybrid",
    focus_title_weight: float = 3.0,
    focus_body_weight: float = 2.0,
    mute_penalty: float = 6.0,
    feedback_agg: str = "mean",
) -> dict:
    """为单篇论文计算 keyword_score、lexical_score、pref_score、vector_score 与 total_score。"""
    kws = [k.lower() for k in (security_keywords if security_keywords is not None else DEFAULT_SECURITY_KEYWORDS) if k]
    haystack = _item_text(item)
    hay_lower = haystack.lower()
    item_toks = _token_set(haystack)

    # 1. 纯关键词基线分（词边界匹配，标题命中加倍）
    title_text = str(item.get("title") or "")
    title_lower = title_text.lower()
    title_toks = _token_set(title_text)
    title_hits = match_keywords(title_text, kws)
    all_hits = match_keywords(haystack, kws)
    body_only_hits = [k for k in all_hits if k not in title_hits]
    cats = (item.get("extra") or {}).get("categories", [])
    cat_bonus = 0.5 if "cs.CR" in cats else 0.0
    keyword_score = 2.0 * len(title_hits) + 1.0 * len(body_only_hits) + cat_bonus

    # 2. 词面记忆画像分（current_focus + spots + 历史按钮反馈）
    lexical_raw = 0.0
    focus_toks = _token_set(current_focus)
    if focus_toks:
        overlap = focus_toks & item_toks
        lexical_raw += 2.5 * len(overlap)

    for sp in spots or ():
        title = str(sp.get("title") or "").strip()
        if not title:
            continue
        sp_toks = _token_set(title)
        if title.lower() in hay_lower or (sp_toks and sp_toks.issubset(item_toks)):
            if "level" in sp:
                weak_factor = 1.5 - min(1.0, float(sp["level"]) / 3.0)
            else:
                weak_factor = 1.5 - min(1.0, float(sp.get("mastery", 0.5)))
            lexical_raw += 2.0 * weak_factor

    # D63：相似反馈取平均而不是累加。累加时最近 200 条反馈能把词面分推到 −8 ~ −14，
    # 向量分（±1 量级）完全被淹没，hybrid 实际等于 lexical（R6 回放发现）。取平均后这一项限在 ±3。
    item_id = item.get("id")
    fb_terms: list[float] = []
    for fb in feedback_rows or ():
        action = fb.get("action")
        if item_id is not None and fb.get("item_id") == item_id and action == "not_interested":
            lexical_raw -= 10.0
            continue
        fb_q = fb.get("quarantined_json") or {}
        fb_text = f"{fb.get('title', '')} {fb_q.get('summary', '') if isinstance(fb_q, dict) else ''}"
        fb_toks = _token_set(fb_text)
        shared = len(fb_toks & item_toks)
        if not shared:
            continue
        if action in ("to_read", "deep_read"):
            fb_terms.append(min(3.0, 0.8 * shared))
        elif action == "not_interested":
            fb_terms.append(-min(3.0, 0.8 * shared))
    if fb_terms:
        # feedback_agg="sum" 是 D63 之前的累加公式，只给 D74 评测和标注抽样当对照，线上一律取平均
        lexical_raw += sum(fb_terms) if feedback_agg == "sum" else sum(fb_terms) / len(fb_terms)

    # 3. 显式主动偏好（proactive_prefs：关注主题加权，屏蔽主题强降权且不被来源权重稀释）
    pref_raw = 0.0
    prefs = proactive_prefs or {}
    for topic in prefs.get("focus_topics") or ():
        if _match_topic(topic, title_text, title_lower, title_toks):
            pref_raw += focus_title_weight
        elif _match_topic(topic, haystack, hay_lower, item_toks):
            pref_raw += focus_body_weight
    for topic in prefs.get("mute_topics") or ():
        if _match_topic(topic, haystack, hay_lower, item_toks):
            pref_raw -= mute_penalty

    weight = float((source_weights or {}).get("arxiv", 1.0))
    lexical_score = lexical_raw * weight
    vec_val = float(vector_score) if mode == "hybrid" else 0.0
    profile_score = lexical_score + pref_raw + vec_val
    total_score = keyword_score if mode == "keyword" else (keyword_score + profile_score)
    return {
        **item,
        "keyword_score": round(keyword_score, 4),
        "lexical_score": round(lexical_score, 4),
        "pref_score": round(pref_raw, 4),
        "vector_score": round(vec_val, 4),
        "profile_score": round(profile_score, 4),
        "total_score": round(total_score, 4),
    }


VECTOR_WEIGHT = 2.0


def _standardize(scores: list[float]) -> list[float]:
    """D63：向量兴趣分在当批候选里做标准化（z 分数）再乘 VECTOR_WEIGHT。

    原始分是余弦相似度的加权差，所有候选都挤在一个很窄的区间里（0.2–0.6），绝对值没有意义、
    只有相对高低有意义；标准化后一个标准差约等于 2 分，和一个焦点词命中（2.5）、一个关注主题（2–3）同量级。"""
    vals = [float(v) for v in scores]
    if len(vals) < 2:
        return [0.0] * len(vals)
    mean = sum(vals) / len(vals)
    std = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5
    if std < 1e-9:
        return [0.0] * len(vals)
    return [VECTOR_WEIGHT * (v - mean) / std for v in vals]


def _weighted_centroid(vecs: np.ndarray, weights: list[float]) -> np.ndarray | None:
    if len(weights) == 0 or vecs.shape[0] == 0:
        return None
    w = np.asarray(weights, dtype=np.float32).reshape(-1, 1)
    c = np.sum(vecs * w, axis=0)
    norm = float(np.linalg.norm(c))
    if norm <= 1e-12:
        return None
    return (c / norm).astype(np.float32)


async def compute_interest_vector_scores(
    items: list[dict],
    *,
    embedder,
    current_focus: str = "",
    proactive_prefs: dict[str, list[str]] | None = None,
    feedback_rows: list[dict] | None = None,
    pos_weight: float = 4.0,
    neg_weight: float = 3.0,
    max_feedback_samples: int = 30,
) -> list[float]:
    """用正/负兴趣样本构造归一化中心向量，计算每篇候选论文的语义兴趣得分。"""
    if not items or embedder is None:
        return [0.0] * len(items)

    prefs = proactive_prefs or {}
    pos_samples: list[tuple[str, float]] = []
    neg_samples: list[tuple[str, float]] = []

    if current_focus and current_focus.strip():
        pos_samples.append((current_focus.strip(), 1.5))
    focus_topics = prefs.get("focus_topics") or []
    if focus_topics:
        pos_samples.append((" ".join(focus_topics), 1.5))
    mute_topics = prefs.get("mute_topics") or []
    if mute_topics:
        neg_samples.append((" ".join(mute_topics), 1.2))

    fb_used = 0
    for fb in feedback_rows or ():
        if fb_used >= max_feedback_samples:
            break
        action = fb.get("action")
        if action not in ("deep_read", "to_read", "not_interested"):
            continue
        fb_q = fb.get("quarantined_json") or {}
        fb_text = f"{fb.get('title', '')} {fb_q.get('summary', '') if isinstance(fb_q, dict) else ''}".strip()
        if not fb_text:
            continue
        fb_used += 1
        if action == "deep_read":
            pos_samples.append((fb_text, 1.2))
        elif action == "to_read":
            pos_samples.append((fb_text, 0.8))
        elif action == "not_interested":
            neg_samples.append((fb_text, 1.0))

    if not pos_samples and not neg_samples:
        return [0.0] * len(items)

    item_texts = [_item_text(it) for it in items]
    all_texts = [t for t, _ in pos_samples] + [t for t, _ in neg_samples] + item_texts
    try:
        vecs = await embedder.embed(all_texts)
    except Exception as e:
        log.warning("interest vector embedding failed, falling back to lexical ranking: %r", e)
        return [0.0] * len(items)

    n_pos = len(pos_samples)
    n_neg = len(neg_samples)
    v_pos = _weighted_centroid(vecs[:n_pos], [w for _, w in pos_samples]) if n_pos else None
    v_neg = _weighted_centroid(vecs[n_pos:n_pos + n_neg], [w for _, w in neg_samples]) if n_neg else None
    item_vecs = vecs[n_pos + n_neg:]

    scores: list[float] = []
    for i in range(len(items)):
        vi = item_vecs[i]
        s_pos = float(np.dot(vi, v_pos)) if v_pos is not None else 0.0
        s_neg = float(np.dot(vi, v_neg)) if v_neg is not None else 0.0
        scores.append(pos_weight * s_pos - neg_weight * s_neg)
    return scores


def rank_papers(
    items: list[dict],
    *,
    store=None,
    current_focus: str | None = None,
    spots: list[dict] | None = None,
    feedback_rows: list[dict] | None = None,
    source_weights: dict[str, float] | None = None,
    security_keywords: list[str] | None = None,
    proactive_prefs: dict[str, list[str]] | None = None,
    vector_scores: list[float] | None = None,
    mode: str = "hybrid",
    focus_title_weight: float = 3.0,
    focus_body_weight: float = 2.0,
    mute_penalty: float = 6.0,
    feedback_agg: str = "mean",
) -> list[dict]:
    """按记忆画像 + 关键词对论文列表确定性重排（同步接口，向后兼容）。"""
    if store is not None:
        s_focus, s_spots, s_fb, s_weights = _load_profile_from_store(store)
        current_focus = s_focus if current_focus is None else current_focus
        spots = s_spots if spots is None else spots
        feedback_rows = s_fb if feedback_rows is None else feedback_rows
        source_weights = s_weights if source_weights is None else source_weights
        if proactive_prefs is None:
            proactive_prefs = _load_prefs_from_store(store)

    vscores = _standardize(vector_scores) if vector_scores is not None and mode == "hybrid" else (
        vector_scores if vector_scores is not None else [0.0] * len(items))
    scored = [
        score_paper(
            it,
            current_focus=current_focus or "",
            spots=spots,
            feedback_rows=feedback_rows,
            source_weights=source_weights,
            security_keywords=security_keywords,
            proactive_prefs=proactive_prefs,
            vector_score=vscores[i] if i < len(vscores) else 0.0,
            mode=mode,
            focus_title_weight=focus_title_weight,
            focus_body_weight=focus_body_weight,
            mute_penalty=mute_penalty,
            feedback_agg=feedback_agg,
        )
        for i, it in enumerate(items)
    ]
    scored.sort(key=lambda x: (x["total_score"], float(x.get("published") or 0.0)), reverse=True)
    return scored


async def rank_papers_async(
    items: list[dict],
    *,
    store=None,
    embedder=None,
    current_focus: str | None = None,
    spots: list[dict] | None = None,
    feedback_rows: list[dict] | None = None,
    source_weights: dict[str, float] | None = None,
    security_keywords: list[str] | None = None,
    proactive_prefs: dict[str, list[str]] | None = None,
    mode: str = "hybrid",
    pos_weight: float = 4.0,
    neg_weight: float = 3.0,
    focus_title_weight: float = 3.0,
    focus_body_weight: float = 2.0,
    mute_penalty: float = 6.0,
    max_feedback_samples: int = 30,
    feedback_agg: str = "mean",
) -> list[dict]:
    """异步论文重排：支持 keyword / lexical / hybrid 三模式，无 embedder 自动平滑降级。"""
    if store is not None:
        s_focus, s_spots, s_fb, s_weights = _load_profile_from_store(store)
        current_focus = s_focus if current_focus is None else current_focus
        spots = s_spots if spots is None else spots
        feedback_rows = s_fb if feedback_rows is None else feedback_rows
        source_weights = s_weights if source_weights is None else source_weights
        if proactive_prefs is None:
            proactive_prefs = _load_prefs_from_store(store)

    if mode == "hybrid" and embedder is not None:
        vscores = await compute_interest_vector_scores(
            items,
            embedder=embedder,
            current_focus=current_focus or "",
            proactive_prefs=proactive_prefs,
            feedback_rows=feedback_rows,
            pos_weight=pos_weight,
            neg_weight=neg_weight,
            max_feedback_samples=max_feedback_samples,
        )
    else:
        vscores = [0.0] * len(items)

    return rank_papers(
        items,
        store=None,
        current_focus=current_focus,
        spots=spots,
        feedback_rows=feedback_rows,
        source_weights=source_weights,
        security_keywords=security_keywords,
        proactive_prefs=proactive_prefs,
        vector_scores=vscores,
        mode=mode,
        focus_title_weight=focus_title_weight,
        focus_body_weight=focus_body_weight,
        mute_penalty=mute_penalty,
        feedback_agg=feedback_agg,
    )


def rank_news(
    items: list[dict],
    *,
    store=None,
    current_focus: str | None = None,
    source_weights: dict[str, float] | None = None,
    proactive_prefs: dict[str, list[str]] | None = None,
) -> list[dict]:
    """对 builder 动态与 RSS 资讯按 source_weights、current_focus 和 proactive_prefs 确定性排序。"""
    if store is not None:
        s_focus, _, _, s_weights = _load_profile_from_store(store)
        current_focus = s_focus if current_focus is None else current_focus
        source_weights = s_weights if source_weights is None else source_weights
        if proactive_prefs is None:
            proactive_prefs = _load_prefs_from_store(store)

    focus_toks = _token_set(current_focus or "")
    weights = source_weights or {}
    prefs = proactive_prefs or {}
    scored: list[dict] = []
    for it in items:
        src = str(it.get("source") or "rss")
        netloc = urllib.parse.urlparse(it.get("url") or "").netloc.lower()
        key = f"{src}:{netloc}" if netloc and f"{src}:{netloc}" in weights else src
        w = float(weights.get(key, weights.get(src, 1.0)))
        haystack = _item_text(it)
        hay_lower = haystack.lower()
        item_toks = _token_set(haystack)
        overlap = len(focus_toks & item_toks) if focus_toks else 0
        pref_delta = 0.0
        for topic in prefs.get("focus_topics") or ():
            if _match_topic(topic, haystack, hay_lower, item_toks):
                pref_delta += 1.0
        for topic in prefs.get("mute_topics") or ():
            if _match_topic(topic, haystack, hay_lower, item_toks):
                pref_delta -= 3.0
        total = w + 0.5 * overlap + pref_delta
        scored.append({**it, "source_weight": w, "pref_score": round(pref_delta, 4), "total_score": round(total, 4)})
    scored.sort(key=lambda x: (x["total_score"], float(x.get("published") or 0.0)), reverse=True)
    return scored
