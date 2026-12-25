"""早报里的两段：论文（顶会池每天 3 篇 / arXiv 最多 5 篇）和 Builder 与安全动态（最多 5 条）。

排序、条数和版面由代码定；主模型只看分读后的标题和摘要，写一句亮点或一小段中文概述，写不出来就用摘要兜底。
"""
import logging

from ...llm import parse_json
from ...personal.cards import button, md, row
from ...personal.ext import Section
from ...personal.profile import parse_proactive_prefs

log = logging.getLogger("myagent.papers")
_PLATFORM_LABELS = {"x": "X", "podcast": "播客", "blog": "博客", "rss": "安全RSS"}


def _platform_label(item: dict) -> str:
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    return str(extra.get("platform") or _PLATFORM_LABELS.get(item.get("source"), item.get("source", "资讯")))


async def _write_paper_highlights(
    llm,
    top_papers: list[dict],
    *,
    proactive_prefs: dict[str, list[str]] | None = None,
) -> list[str]:
    """只为前 5 篇论文生成一句话中文亮点；失败时回退到隔离摘要。"""
    if not top_papers:
        return []
    fallbacks = [
        ((p.get("quarantined_json") or {}).get("summary") or p["title"])[:140]
        for p in top_papers
    ]
    lines = []
    for idx, p in enumerate(top_papers):
        q = p.get("quarantined_json") or {}
        summary = q.get("summary") or p["title"]
        lines.append(f"{idx}. 标题: {p['title']}\n   摘要: {summary}")
    prefs = proactive_prefs or {}
    topics = "、".join(prefs.get("focus_topics") or []) or "PII Extraction、Model Memorization、Eval、RSI"
    style_hint = f"风格要求：{'；'.join(prefs['brief_style'])}。" if prefs.get("brief_style") else ""
    prompt = (
        f"你是早报论文亮点生成器（聚焦 {topics} 方向）。{style_hint}"
        "请根据下面几篇论文的客观标题和摘要，为每篇写一句精炼的中文推荐亮点（不超过 60 字）。\n"
        '严格输出 JSON：{"highlights": ["第0篇亮点", "第1篇亮点", ...]}\n\n'
        + "\n".join(lines)
    )
    try:
        raw = await llm.complete([{"role": "user", "content": prompt}], json_mode=True)
        data = parse_json(raw)
        hl = data.get("highlights")
        if isinstance(hl, list) and hl:
            return [str(hl[i]) if i < len(hl) and str(hl[i]).strip() else fallbacks[i]
                    for i in range(len(top_papers))]
    except Exception as e:
        log.warning("paper highlight generation failed, using fallback: %r", e)
    return fallbacks


async def _write_news_digests(llm, top_news: list[dict]) -> list[dict]:
    """只基于隔离后的标题、作者/平台与摘要，为前 5 条动态生成中文“谁在哪说了什么 + 一小段中文概述”。"""
    if not top_news:
        return []
    fallbacks: list[dict] = []
    lines: list[str] = []
    for idx, n in enumerate(top_news):
        q = n.get("quarantined_json") or {}
        extra = n.get("extra") if isinstance(n.get("extra"), dict) else {}
        plat = _platform_label(n)
        who = str(extra.get("author") or extra.get("feed") or "").strip()
        summary = str(q.get("summary") or n["title"]).strip()
        fb_head = f"{who} 在 {plat} 分享：{n['title'][:60]}" if who else f"[{plat}] {n['title'][:70]}"
        fallbacks.append({"headline": fb_head, "overview": summary[:160]})
        lines.append(
            f"{idx}. 平台: {plat} | 作者/来源: {who or '未知'}\n"
            f"   原标题: {n['title'][:140]}\n"
            f"   隔离摘要: {summary[:220]}"
        )
    prompt = (
        "你是早报 Builder 与安全动态中文整理助手。请只根据下面经过隔离的条目信息，把每条整理成通俗易懂的中文：\n"
        "- headline：一句话标明「谁在哪个平台说了什么或做了什么」（不超过 45 字，人名与关键技术名词可保留英文）\n"
        "- overview：一小段中文概述（2–3 句，约 60–120 字，讲清楚核心观点、发布内容或结论）\n"
        '严格输出 JSON：{"digests": [{"headline": "...", "overview": "..."}]}\n\n'
        + "\n".join(lines)
    )
    try:
        raw = await llm.complete([{"role": "user", "content": prompt}], json_mode=True)
        data = parse_json(raw)
        dg = data.get("digests")
        if isinstance(dg, list) and dg:
            out: list[dict] = []
            for i in range(len(top_news)):
                item = dg[i] if i < len(dg) and isinstance(dg[i], dict) else {}
                head = str(item.get("headline") or "").strip() or fallbacks[i]["headline"]
                over = str(item.get("overview") or "").strip() or fallbacks[i]["overview"]
                out.append({"headline": head, "overview": over})
            return out
    except Exception as e:
        log.warning("news digest generation failed, using fallback: %r", e)
    return fallbacks


SLOT_LABELS = {"new": "新", "explore": "探索"}


def paper_tag(p: dict) -> str:
    """顶会论文的前缀：[NeurIPS 2025 · 新]；arXiv 论文没有前缀。"""
    extra = p.get("extra") or {}
    if p.get("source") != "venue" or not extra.get("venue"):
        return ""
    parts = [f"{extra['venue']} {extra.get('year', '')}".strip()]
    if extra.get("track") == "datasets_benchmarks":
        parts[0] += " D&B"
    if SLOT_LABELS.get(extra.get("slot")):
        parts.append(SLOT_LABELS[extra["slot"]])
    return "[" + " · ".join(parts) + "] "


def _button(item: dict, label: str, action: str, type_: str = "default") -> dict:
    return button(label, type_, kind="brief_feedback", item_id=item["id"], action=action)


async def paper_section(store, llm, papers: list[dict], *, venue_mode: bool = False) -> Section:
    """重点论文 + 每篇三个按钮（不感兴趣 / 加入待读 / 深读）。"""
    top = papers[:5]
    pref_block = store.block("proactive_prefs")
    prefs = parse_proactive_prefs(pref_block["value"] if pref_block else "")
    highlights = await _write_paper_highlights(llm, top, proactive_prefs=prefs)
    venue_mode = any(p.get("source") == "venue" for p in top) or venue_mode
    lines = [f"**🏛️ 顶会论文（{len(top)} 篇）**" if venue_mode else "**🛡️ arXiv 重点论文（Top-5）**"]
    if top:
        for i, (p, hl) in enumerate(zip(top, highlights), 1):
            link = p.get("url") or ""
            title_md = f"[{p['title']}]({link})" if link else p["title"]
            score = "" if (p.get("extra") or {}).get("slot") == "explore" else f"（总分 {p.get('total_score', 0):.1f}）"
            lines.append(f"{i}. {paper_tag(p)}{title_md}{score}\n   亮点：{hl}")
    elif venue_mode:
        lines.append("- 今天没有可推的顶会论文（论文池第一次建立要几分钟到半小时，可以用 /papers 查看进度）。")
    else:
        lines.append("- 今日暂无命中聚焦方向（PII Extraction / Model Memorization / Eval / RSI）的新论文。")
    elements = [{"tag": "hr"}, md(f"**论文快速反馈（{len(top)} 篇）**")] if top else []
    for i, p in enumerate(top, 1):
        elements += [md(f"{i}. {paper_tag(p)}**{p['title']}**"),
                     row(_button(p, "不感兴趣", "not_interested"), _button(p, "加入待读", "to_read", "primary"), _button(p, "深读", "deep_read"))]
    record = [{"id": p["id"], "source": p.get("source") or "arxiv", "title": p["title"],
               "venue": (p.get("extra") or {}).get("venue"), "slot": (p.get("extra") or {}).get("slot"),
               **{k: p.get(k, 0.0) for k in ("keyword_score", "lexical_score", "pref_score", "vector_score", "total_score")}}
              for p in top]
    return Section("\n".join(lines), elements, {"items": record})


async def news_section(llm, news: list[dict]) -> Section:
    """动态概述 + 每条两个按钮（有用 / 无用），按来源调权重。"""
    top = news[:5]
    digests = await _write_news_digests(llm, top)
    lines = ["**📡 Builder 与安全动态（Top-5）**"]
    elements = [{"tag": "hr"}, md("**资讯来源反馈（Top-5）**")] if top else []
    for i, (n, dg) in enumerate(zip(top, digests), 1):
        plat, link = _platform_label(n), n.get("url") or ""
        head_md = f"[{dg['headline']}]({link})" if link else dg["headline"]
        lines.append(f"{i}. **{head_md}**（{plat}）\n   概述：{dg['overview']}")
        elements += [md(f"- [{plat}] {dg['headline'][:80]}"),
                     row(_button(n, "有用", "useful", "primary"), _button(n, "无用", "useless"))]
    if not top:
        lines.append("- 今日暂无新增动态。")
    record = [{"id": n["id"], "source": n["source"], "title": n["title"], "total_score": n.get("total_score", 0.0)} for n in top]
    return Section("\n".join(lines), elements, {"items": record})
