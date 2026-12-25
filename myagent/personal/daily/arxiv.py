"""arXiv 只读查询与关键词过滤（D14）。论文早报、科研跟踪和独立判断都要用，所以放在底座。

规则由代码确定性执行：
- 限定在 cs.CR / cs.CL / cs.LG / cs.AI 分类内，标题或摘要必须命中安全/研究方向关键词
  （如 PII Extraction、Model Memorization、Eval、RSI 或 sources.toml 自定义关键词）。
"""
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from .fetch import get_text, timestamp
from .quarantine import RawItem

ATOM_NS = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
SEC_CATS = {"cs.CR", "cs.CL", "cs.LG", "cs.AI"}


def match_keywords(text: str, keywords: list[str]) -> list[str]:
    """用词边界匹配英文关键词，避免短词（如 rsi / eval）误命中无关单词。"""
    if not text or not keywords:
        return []
    low = text.lower()
    hits: list[str] = []
    for kw in keywords:
        k = str(kw).strip()
        if not k:
            continue
        if k.isascii():
            if re.search(rf"\b{re.escape(k)}\b", text, re.I):
                hits.append(k)
        elif k.lower() in low:
            hits.append(k)
    return hits


def parse_arxiv_atom(xml_text: str, *, security_keywords: list[str] = (),
                     categories: set[str] | None = SEC_CATS, filter_hits: bool = True) -> list[dict]:
    """解析 arXiv Atom XML 并严格按关键词过滤（仅保留聚焦方向论文）。categories=None 时不限分类（D73 按目标查询）。"""
    kws = [str(k).strip() for k in security_keywords if str(k).strip()]
    root = ET.fromstring(xml_text)
    items: list[dict] = []
    for entry in root.findall("a:entry", ATOM_NS):
        raw_id = (entry.findtext("a:id", "", ATOM_NS) or "").strip()
        ext_id = re.sub(r"v\d+$", "", raw_id.rsplit("/", 1)[-1]) if raw_id else ""
        title = " ".join((entry.findtext("a:title", "", ATOM_NS) or "").split())
        summary = " ".join((entry.findtext("a:summary", "", ATOM_NS) or "").split())
        if not title and not ext_id:
            continue
        cats: list[str] = []
        for cat in entry.findall("a:category", ATOM_NS):
            term = (cat.attrib.get("term") or "").strip()
            if term and term not in cats:
                cats.append(term)
        prim = entry.find("arxiv:primary_category", ATOM_NS)
        if prim is not None:
            term = (prim.attrib.get("term") or "").strip()
            if term and term not in cats:
                cats.insert(0, term)

        cat_set = set(cats)
        haystack = f"{title}\n{summary}"
        kw_hits = match_keywords(haystack, kws)
        allowed_cat = categories is None or (not cat_set) or bool(cat_set & categories)
        if not (allowed_cat and (kw_hits or not filter_hits)):
            continue

        url = raw_id if raw_id.startswith("http") else (f"https://arxiv.org/abs/{ext_id}" if ext_id else "")
        published = timestamp(entry.findtext("a:published", "", ATOM_NS))
        items.append(
            RawItem(
                source="arxiv",
                ext_id=ext_id or title[:64],
                url=url,
                title=title,
                published=published,
                body=summary,
                extra={"categories": cats, "keyword_hits": kw_hits},
            ).to_dict()
        )
    return items


async def query(search: str, *, n: int, sort: str = "submittedDate", opener=None) -> str:
    """查一次 arXiv 官方 API（只读），返回 Atom 原文。"""
    q = urllib.parse.urlencode({"search_query": search, "start": 0, "max_results": int(n), "sortBy": sort, "sortOrder": "descending"})
    return await get_text(f"https://export.arxiv.org/api/query?{q}", opener)


async def fetch_arxiv_window(keywords: list[str], since: datetime, until: datetime, *, max_results: int = 50,
                             opener=None) -> list[dict]:
    """D73 ⑥：一个科研目标每周用自己的检索词查一次 arXiv 官方 API（只读，只取这段时间里提交的）。

    不限分类：用户的课题不一定在 cs.CR / cs.CL 里；关键词门槛照旧由代码在标题 + 摘要上再过一遍。
    时间窗按 UTC 写进 submittedDate（arXiv 的约定）。"""
    kws = [str(k).strip() for k in keywords if str(k).strip()][:8]
    if not kws:
        return []
    utc = lambda d: d.astimezone(timezone.utc).strftime("%Y%m%d%H%M")
    kw_clause = " OR ".join(f'all:"{k}"' for k in kws)
    xml_text = await query(f"({kw_clause}) AND submittedDate:[{utc(since)} TO {utc(until)}]", n=max_results, opener=opener)
    return parse_arxiv_atom(xml_text, security_keywords=kws, categories=None)


async def search_arxiv(groups: list[list[str]], *, max_results: int = 12, opener=None) -> list[dict]:
    """D81 ④：按相关度查 arXiv（只读，不限年份和分类）。groups = [[短语, 短语], ...]，组内都要出现，组间满足一个就行。

    不再用代码复核关键词：arXiv 会做词形还原（agent / agents），按字面复核会把对的删掉；相不相关交给后面的排序和细读。"""
    groups = [[w for w in g if w.strip()] for g in groups]
    clause = " OR ".join("(" + " AND ".join(f'all:"{w}"' for w in g) + ")" for g in groups if g)
    if not clause:
        return []
    xml_text = await query(clause, n=max_results, sort="relevance", opener=opener)
    return parse_arxiv_atom(xml_text, categories=None, filter_hits=False)
