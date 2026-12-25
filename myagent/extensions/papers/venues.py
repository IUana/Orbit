"""顶会论文官网列表（D63）：每一届会议一个 Edition，解析器把官网页面变成固定字段的论文列表。

为什么用官网而不是聚合站：DBLP、OpenReview、ACM 数字图书馆都有反爬验证（不能绕过）；Semantic Scholar /
OpenAlex 不带 key 时基本不可用。官网的会议归属也最准。代价是每个站一个解析器，网站改版要跟着修，
所以解析失败只返回空列表、写日志，不拖垮早报。

数据来源（2026-12 实测）：
- NeurIPS / ICLR / ICML：虚拟会场的 orals-posters JSON，一次请求带全部摘要；按 sourceurl 只留主会（NeurIPS 另收 D&B）。
  2026 届的 JSON 摘要全空（会议刚开完、官网还没补），这时只能按标题筛，摘要去 arXiv 补；官网补上后下次刷新会更新。
- ACL / EMNLP / NAACL：ACL Anthology 的卷页（long / short / main），标题和摘要都在页面里。
- USENIX Security：technical-sessions 页面，带摘要。
- NDSS：accepted-papers 列表只有标题，摘要在每篇的页面上（只给过了标题门槛的那几篇取）。
- IEEE S&P：accepted-papers.html，只有标题。
- CCS：每年网站都不一样（2024 表格、2025 JSON、2026 议程页），只有标题。
只有标题的会议，摘要由调用方去 arXiv 按标题查预印本补。

HTML 页面都要检查标题里的年份：NDSS 2027 的网址实测会跳到 2017 年的旧页面，S&P 的 program-papers 页也是旧内容。
"""
import html
import json
import logging
import re
from dataclasses import dataclass

log = logging.getLogger("myagent.personal.venues")


@dataclass(frozen=True)
class Edition:
    venue: str          # 展示名，比如 "NeurIPS"、"USENIX Security"
    year: int
    url: str
    parser: str         # PARSERS 里的名字
    track: str = "main"
    has_abstract: bool = True
    year_check: bool = False    # HTML 页面：<title> / <h1> 里必须出现这一年

    @property
    def id(self) -> str:
        return f"{self.venue}:{self.year}:{self.track}"


# ---------------- 工具函数 ----------------
_TAG = re.compile(r"<[^>]+>")


def strip_tags(text: str) -> str:
    return " ".join(html.unescape(_TAG.sub(" ", text or "")).split())


def norm_title(title: str) -> str:
    """去重用：小写、只留字母数字。官网和 arXiv 的标点、大小写、连字符写法经常不一样。"""
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def _paper(title, url="", abstract="", authors="") -> dict:
    return {"title": strip_tags(title)[:400], "url": url, "abstract": strip_tags(abstract)[:6000],
            "authors": strip_tags(authors)[:600]}


def page_year_ok(text: str, year: int) -> bool:
    """页面 <title> 或第一个 <h1> 里要有这一年；两个都没有年份时放行（交给论文数下限兜底）。"""
    heads = re.findall(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)[:1] + \
        re.findall(r"<h1[^>]*>(.*?)</h1>", text, re.S | re.I)[:1]
    years = [int(y) for h in heads for y in re.findall(r"\b(20\d\d)\b", strip_tags(h))]
    return not years or year in years


# ---------------- 解析器 ----------------
def parse_miniconf(text: str, *, venue: str, year: int, track: str = "main") -> list[dict]:
    """NeurIPS / ICLR / ICML 的 orals-posters JSON。同一篇 oral 会出现两次（Oral + Oral Poster），按标题去重。"""
    data = json.loads(text)
    rows = data.get("results", []) if isinstance(data, dict) else data
    # NeurIPS 2026 把 D&B 赛道改名为 Evaluations_and_Datasets_Track，两个名字都认
    if track == "datasets_benchmarks":
        tracks = ("Datasets_and_Benchmarks_Track", "Evaluations_and_Datasets_Track")
    else:
        tracks = ("Conference",)
    wants = [f"{venue}.cc/{year}/{t}" for t in tracks]
    out, seen = [], set()
    for r in rows:
        if not isinstance(r, dict) or not any(w in str(r.get("sourceurl") or "") for w in wants):
            continue
        title = str(r.get("name") or "")
        key = norm_title(title)
        if not key or key in seen:
            continue
        seen.add(key)
        authors = ", ".join(str(a.get("fullname") or "") for a in (r.get("authors") or []) if isinstance(a, dict))
        url = str(r.get("paper_url") or "")
        if not url.startswith("http"):
            url = f"https://{venue.lower()}.cc{r.get('virtualsite_url') or ''}"
        out.append(_paper(title, url, str(r.get("abstract") or ""), authors))
    return out


_ACL_TITLE = re.compile(r'<strong><a class=align-middle href=/(\d{4}\.[a-z0-9-]+\.(\d+))/>(.*?)</a></strong>', re.S)
_ACL_ABS = re.compile(r'id=abstract-([0-9a-z-]+)><div[^>]*>(.*?)</div>', re.S)


def parse_acl_volume(text: str) -> list[dict]:
    """ACL Anthology 卷页。编号 0 是前言（front matter），跳过。摘要的 id 把 "." 写成 "--"。"""
    text = re.sub(r"</?span[^>]*>", "", text)      # acl-fixed-case 包住单个大写字母，按空格拆会把词拆碎
    abstracts = {m.group(1): m.group(2) for m in _ACL_ABS.finditer(text)}
    out = []
    for m in _ACL_TITLE.finditer(text):
        pid, num, title = m.group(1), m.group(2), m.group(3)
        if num == "0":
            continue
        out.append(_paper(title, f"https://aclanthology.org/{pid}/", abstracts.get(pid.replace(".", "--"), "")))
    return out


def parse_usenix(text: str) -> list[dict]:
    """USENIX Security technical-sessions：每篇是一个 node-paper article，摘要在 field-paper-description-long。"""
    out = []
    for block in re.split(r'<article id="node-\d+" class="node node-paper', text)[1:]:
        m = re.search(r'<h2>\s*<a href="([^"]+)">(.*?)</a>', block, re.S)
        if not m:
            continue
        ab = re.search(r'field-paper-description-long[^>]*>(.*?)</div>', block, re.S)
        au = re.search(r'field-paper-people-text.*?<p>(.*?)</p>', block, re.S)
        out.append(_paper(m.group(2), "https://www.usenix.org" + m.group(1), ab.group(1) if ab else "",
                          au.group(1) if au else ""))
    return out


def parse_ndss_list(text: str) -> list[dict]:
    """NDSS accepted-papers：标题 + 单篇页面链接，没有摘要。"""
    out = []
    for m in re.finditer(r'<h2 class="pt-cv-title"><a href="([^"]+)"[^>]*>(.*?)</a></h2>(.*?)(?=<h2 class="pt-cv-title"|$)',
                         text, re.S):
        au = re.search(r"display_authors.*?<p>(.*?)</p>", m.group(3), re.S)
        out.append(_paper(m.group(2), m.group(1), "", au.group(1) if au else ""))
    return out


def parse_ndss_abstract(text: str) -> str:
    """NDSS 单篇页面：paper-data 里第一段是作者（包在 strong 里），后面是摘要。"""
    m = re.search(r'<div class="paper-data">(.*?)</div>', text, re.S)
    if not m:
        return ""
    body = re.sub(r"<strong>.*?</strong>", " ", m.group(1), count=1, flags=re.S)
    return strip_tags(body)[:6000]


def parse_sp(text: str) -> list[dict]:
    """IEEE S&P accepted-papers.html：list-group-item 里 <b>标题</b><br/>作者。"""
    out = []
    for m in re.finditer(r'<div class="list-group-item">\s*<b>(.*?)</b>\s*<br\s*/?>(.*?)</div>', text, re.S):
        out.append(_paper(m.group(1), "", "", m.group(2)))
    return out


_CCS_ID = re.compile(r"^\(\s*[A-Z]?#?\d+\s*\)\s*")


def parse_ccs_json(text: str) -> list[dict]:
    """CCS 2025 式：assets/accepted-papers.json，按轮次分组，标题前面带 "(#18)" 编号。"""
    data = json.loads(text)
    groups = data.values() if isinstance(data, dict) else [data]
    out = []
    for group in groups:
        for r in group if isinstance(group, list) else []:
            if not isinstance(r, dict):
                continue
            authors = ", ".join(str(a.get("name") or "") for a in (r.get("authors") or []) if isinstance(a, dict))
            out.append(_paper(_CCS_ID.sub("", str(r.get("title") or "")), str(r.get("url") or ""), "", authors))
    return out


def parse_ccs_table(text: str) -> list[dict]:
    """CCS 2024 式：表格，每行 <td>标题</td><td>作者</td>。"""
    out = []
    for m in re.finditer(r"<tr>\s*<td>(.*?)</td>\s*<td>(.*?)</td>\s*</tr>", text, re.S):
        out.append(_paper(m.group(1), "", "", m.group(2)))
    return out


def parse_ccs_schedule(text: str) -> list[dict]:
    """CCS 2026 式：议程页，schedule-paper-title 里先是 "(A#777)" 编号再是标题。"""
    out = []
    for m in re.finditer(r'<p class="schedule-paper-title">(.*?)</p>\s*(?:<p class="schedule-authors">(.*?)</p>)?',
                         text, re.S):
        title = re.sub(r'<span class="schedule-paper-id">.*?</span>', "", m.group(1), flags=re.S)
        out.append(_paper(title, "", "", m.group(2) or ""))
    return out


PARSERS = {
    "miniconf": parse_miniconf, "acl": parse_acl_volume, "usenix": parse_usenix, "ndss": parse_ndss_list,
    "sp": parse_sp, "ccs_json": parse_ccs_json, "ccs_table": parse_ccs_table, "ccs_schedule": parse_ccs_schedule,
}


def parse(edition: Edition, text: str) -> list[dict]:
    """按 Edition 选解析器；年份对不上或解析出错都返回空列表（调用方记 status）。"""
    if edition.year_check and not page_year_ok(text, edition.year):
        raise ValueError(f"页面年份不是 {edition.year}（可能跳到了旧页面）")
    fn = PARSERS[edition.parser]
    if edition.parser == "miniconf":
        return fn(text, venue=edition.venue, year=edition.year, track=edition.track)
    return fn(text)


# ---------------- 每届会议的网址 ----------------
# 用户选定的范围（D63）：安全四大 + ML 三大（NeurIPS 另收 Datasets & Benchmarks）+ NLP 三大，只收主会。
# CCS 每年网站不一样：已知年份写死，未知年份把几种格式按顺序试一遍。
_CCS_KNOWN = {
    2024: [("https://www.sigsac.org/ccs/CCS2024/program/accepted-papers.html", "ccs_table")],
    2025: [("https://www.sigsac.org/ccs/CCS2025/assets/accepted-papers.json", "ccs_json")],
    2026: [("https://www.sigsac.org/ccs/CCS2026/program/schedule.html", "ccs_schedule")],
}


def _ccs_guesses(year: int) -> list[tuple[str, str]]:
    base = f"https://www.sigsac.org/ccs/CCS{year}"
    return _CCS_KNOWN.get(year) or [(f"{base}/assets/accepted-papers.json", "ccs_json"),
                                    (f"{base}/program/accepted-papers.html", "ccs_table"),
                                    (f"{base}/program/schedule.html", "ccs_schedule")]


def editions_for(year: int) -> list[list[Edition]]:
    """某一年的全部会议。每个元素是一组候选（按顺序试，第一个解析出论文的算数），多数会议只有一个候选。"""
    yy = year % 100
    out: list[list[Edition]] = []
    for venue in ("NeurIPS", "ICLR", "ICML"):
        url = f"https://{venue.lower()}.cc/static/virtual/data/{venue.lower()}-{year}-orals-posters.json"
        out.append([Edition(venue, year, url, "miniconf")])
    out.append([Edition("NeurIPS", year, f"https://neurips.cc/static/virtual/data/neurips-{year}-orals-posters.json",
                        "miniconf", track="datasets_benchmarks")])
    for venue, vols in (("ACL", ("acl-long", "acl-short")), ("EMNLP", ("emnlp-main",)),
                        ("NAACL", ("naacl-long", "naacl-short"))):
        for vol in vols:
            out.append([Edition(venue, year, f"https://aclanthology.org/volumes/{year}.{vol}/", "acl",
                                track=vol.split("-")[1])])
    out.append([Edition("USENIX Security", year,
                        f"https://www.usenix.org/conference/usenixsecurity{yy}/technical-sessions", "usenix",
                        year_check=True)])
    out.append([Edition("NDSS", year, f"https://www.ndss-symposium.org/ndss{year}/accepted-papers/", "ndss",
                        has_abstract=False, year_check=True)])
    out.append([Edition("S&P", year, f"https://sp{year}.ieee-security.org/accepted-papers.html", "sp",
                        has_abstract=False, year_check=True)])
    out.append([Edition("CCS", year, url, parser, has_abstract=False) for url, parser in _ccs_guesses(year)])
    return out


MIN_PAPERS = 20     # 少于这个数当作“还没公布”（空列表页、占位页），下次再试
