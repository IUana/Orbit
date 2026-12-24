"""arXiv 论文抓取与关键词过滤（D14）。

规则由代码确定性执行：
- 限定在 cs.CR / cs.CL / cs.LG / cs.AI 分类内，标题或摘要必须命中安全/研究方向关键词
  （如 PII Extraction、Model Memorization、Eval、RSI 或 sources.toml 自定义关键词）。
"""
import asyncio
import inspect
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from . import DEFAULT_SECURITY_KEYWORDS, RawItem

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


def _parse_ts(text: str | None) -> float:
    if not text:
        return 0.0
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def parse_arxiv_atom(xml_text: str, *, security_keywords: list[str] | None = None,
                     categories: set[str] | None = SEC_CATS, filter_hits: bool = True) -> list[dict]:
    """解析 arXiv Atom XML 并严格按关键词过滤（仅保留聚焦方向论文）。categories=None 时不限分类（D73 按目标查询）。"""
    kws = [str(k).strip() for k in (security_keywords if security_keywords is not None else DEFAULT_SECURITY_KEYWORDS) if str(k).strip()]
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
        published = _parse_ts(entry.findtext("a:published", "", ATOM_NS))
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


def _urlopen_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


async def fetch_arxiv(keywords: list[str] | None = None, *, max_results: int = 30, opener=None) -> list[dict]:
    """从 arXiv API 按分类与关键词联合检索最新论文，支持注入 opener 以便离线测试。"""
    kws = [str(k).strip() for k in (keywords if keywords is not None else DEFAULT_SECURITY_KEYWORDS) if str(k).strip()]
    cat_clause = "cat:cs.CR OR cat:cs.CL OR cat:cs.LG OR cat:cs.AI"
    kw_clause = " OR ".join(f'all:"{k}"' for k in kws[:20])
    search_query = f"({cat_clause}) AND ({kw_clause})" if kw_clause else cat_clause
    q = urllib.parse.urlencode({
        "search_query": search_query,
        "start": 0,
        "max_results": int(max_results),
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    })
    url = f"https://export.arxiv.org/api/query?{q}"
    if opener is None:
        xml_text = await asyncio.to_thread(_urlopen_text, url)
    else:
        res = opener(url)
        xml_text = await res if inspect.isawaitable(res) else res
        if isinstance(xml_text, bytes):
            xml_text = xml_text.decode("utf-8", errors="replace")
    return parse_arxiv_atom(xml_text, security_keywords=keywords)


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
    q = urllib.parse.urlencode({
        "search_query": f"({kw_clause}) AND submittedDate:[{utc(since)} TO {utc(until)}]",
        "start": 0, "max_results": int(max_results), "sortBy": "submittedDate", "sortOrder": "descending",
    })
    url = f"https://export.arxiv.org/api/query?{q}"
    if opener is None:
        xml_text = await asyncio.to_thread(_urlopen_text, url)
    else:
        res = opener(url)
        xml_text = await res if inspect.isawaitable(res) else res
        if isinstance(xml_text, bytes):
            xml_text = xml_text.decode("utf-8", errors="replace")
    return parse_arxiv_atom(xml_text, security_keywords=kws, categories=None)


async def search_arxiv(groups: list[list[str]], *, max_results: int = 12, opener=None) -> list[dict]:
    """D81 ④：按相关度查 arXiv（只读，不限年份和分类）。groups = [[短语, 短语], ...]，组内都要出现，组间满足一个就行。

    不再用代码复核关键词：arXiv 会做词形还原（agent / agents），按字面复核会把对的删掉；相不相关交给后面的排序和细读。"""
    groups = [[w for w in g if w.strip()] for g in groups]
    clause = " OR ".join("(" + " AND ".join(f'all:"{w}"' for w in g) + ")" for g in groups if g)
    if not clause:
        return []
    q = urllib.parse.urlencode({"search_query": clause, "start": 0, "max_results": int(max_results),
                                "sortBy": "relevance", "sortOrder": "descending"})
    url = f"https://export.arxiv.org/api/query?{q}"
    if opener is None:
        xml_text = await asyncio.to_thread(_urlopen_text, url)
    else:
        res = opener(url)
        xml_text = await res if inspect.isawaitable(res) else res
        if isinstance(xml_text, bytes):
            xml_text = xml_text.decode("utf-8", errors="replace")
    return parse_arxiv_atom(xml_text, categories=None, filter_hits=False)


def _norm(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def match_abstract(xml_text: str, title: str) -> tuple[str, str] | None:
    """从 arXiv 的检索结果里挑出标题和 title 一致的那篇，返回（摘要，arXiv 链接）。

    D63：S&P / CCS / NDSS 的官网只有标题，摘要靠它的 arXiv 预印本补。只认标题规范化后相同、
    或相似度 ≥ 0.92 的（预印本和正式版标题偶尔差一个词），宁可补不到，也不能补成别的论文。"""
    from difflib import SequenceMatcher
    want = _norm(title)
    if not want:
        return None
    root = ET.fromstring(xml_text)
    for entry in root.findall("a:entry", ATOM_NS):
        got = " ".join((entry.findtext("a:title", "", ATOM_NS) or "").split())
        if _norm(got) == want or SequenceMatcher(None, _norm(got), want).ratio() >= 0.92:
            summary = " ".join((entry.findtext("a:summary", "", ATOM_NS) or "").split())
            return summary, (entry.findtext("a:id", "", ATOM_NS) or "").strip()
    return None


async def lookup_abstract(title: str, *, opener=None) -> tuple[str, str] | None:
    """按标题去 arXiv 查预印本摘要（只读查询）。查不到返回 None；网络错误照常抛给调用方。"""
    words = re.findall(r"[A-Za-z0-9]+", title or "")[:20]
    if not words:
        return None
    # 短语查询：写成 ti:(A AND of AND ...) 时停用词会让整个条件落空（实测 0 条）
    q = urllib.parse.urlencode({"search_query": 'ti:"' + " ".join(words) + '"', "start": 0, "max_results": 5})
    url = f"https://export.arxiv.org/api/query?{q}"
    if opener is None:
        xml_text = await asyncio.to_thread(_urlopen_text, url)
    else:
        res = opener(url)
        xml_text = await res if inspect.isawaitable(res) else res
        if isinstance(xml_text, bytes):
            xml_text = xml_text.decode("utf-8", errors="replace")
    return match_abstract(xml_text, title)
