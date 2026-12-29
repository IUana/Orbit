"""找到论文的正文（D94 ①）：先读 arXiv 网页版，没有再读正式版 PDF，最后才是 arXiv 的 PDF。只读、不登录。

只连 HOSTS 里的几个官网，跳转也逐次检查。OpenReview 和 ACM 有反爬验证，不绕：这些论文按标题到 arXiv 上找。
"""
import asyncio
import inspect
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html import unescape

from ...personal.daily.arxiv import query
from .paper_text import Paper, PaperError, parse_html, parse_pdf
from .search import match_abstract

HOSTS = {"arxiv.org", "export.arxiv.org", "aclanthology.org", "proceedings.neurips.cc", "papers.nips.cc", "www.usenix.org",
         "www.ndss-symposium.org", "proceedings.mlr.press", "proceedings.iclr.cc"}
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Orbit; personal reader)"}
MAX_BYTES = 40_000_000
MAX_IMAGE = 4_000_000
GAP = 3.0                               # arXiv 要求自动访问每次间隔 3 秒
ID = r"\d{4}\.\d{4,5}"
_ARXIV = re.compile(rf"(?:arxiv\.org/(?:abs|pdf|html)/|arxiv:\s*|^)({ID})(?:v\d+)?(?:\.pdf)?\b", re.I)


class Unreachable(PaperError):
    """这次没连上，以后还能再试。"""


@dataclass
class Source:
    paper: Paper
    url: str                            # 实际读的是哪个地址
    pdf: bytes = b""                    # 读的是 PDF 时，画关键图那一页要用


def arxiv_id(text: str) -> str:
    m = _ARXIV.search(str(text or "").strip())
    return m.group(1) if m else ""


def official_pdf(url: str) -> str:
    """正式版 PDF 的地址，按各会议官网的固定写法推出来；推不出来给空串。"""
    u = urllib.parse.urlsplit(url or "")
    if u.hostname == "aclanthology.org":
        return f"https://aclanthology.org/{u.path.strip('/').removesuffix('.pdf')}.pdf"
    if u.hostname in ("proceedings.neurips.cc", "papers.nips.cc") and "/hash/" in u.path:
        return f"https://{u.hostname}" + u.path.replace("/hash/", "/file/").replace("-Abstract", "-Paper").removesuffix(".html") + ".pdf"
    if u.hostname == "proceedings.mlr.press" and u.path.endswith(".html"):
        name = u.path.rsplit("/", 1)[-1].removesuffix(".html")
        return f"https://{u.hostname}{u.path.removesuffix('.html')}/{name}.pdf"
    return url if u.path.endswith(".pdf") and u.hostname in HOSTS else ""


def _allowed(url: str) -> bool:
    u = urllib.parse.urlsplit(url)
    return u.scheme == "https" and u.hostname in HOSTS and u.port in (None, 443) and not u.username


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl):
            raise PaperError("官网把下载地址转到了别的网站")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str) -> bytes:
    with urllib.request.build_opener(_Redirects).open(urllib.request.Request(url, headers=HEADERS), timeout=40) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise PaperError("文件太大了")
    return data


class Fetcher:
    """去官网取东西的一方。fetcher(url) → bytes / str 由测试注入。"""

    def __init__(self, fetcher=None):
        self.fetcher, self.lock, self.last = fetcher, asyncio.Lock(), 0.0

    async def get(self, url: str) -> bytes:
        """404、403 抛 PaperError（没有这一版）；断网、超时、对方出错抛 Unreachable（过会儿再试）。"""
        if not _allowed(url):
            raise PaperError("不读这个网站")
        try:
            if self.fetcher is not None:
                res = self.fetcher(url)
                res = await res if inspect.isawaitable(res) else res
                return res.encode("utf-8") if isinstance(res, str) else res
            async with self.lock:
                if "arxiv.org" in url:
                    await asyncio.sleep(max(0.0, self.last + GAP - time.monotonic()))
                try:
                    return await asyncio.to_thread(_open, url)
                finally:
                    self.last = time.monotonic()
        except urllib.error.HTTPError as e:
            raise (Unreachable if e.code == 429 or e.code >= 500 else PaperError)(f"官网返回 {e.code}") from e
        except (OSError, TimeoutError) as e:
            raise Unreachable("没连上官网") from e

    async def find(self, title: str) -> str:
        """按标题在 arXiv 上找，标题要对得上（D63 的标准）。返回编号，没有给空串。"""
        words = re.findall(r"[A-Za-z0-9]+", title or "")[:20]
        if not words:
            return ""
        xml = await query('ti:"' + " ".join(words) + '"', n=5, sort="relevance", opener=self.get)
        try:
            hit = match_abstract(xml, title)
        except SyntaxError as e:                     # ElementTree 的 ParseError：返回的不是查询结果
            raise Unreachable("arXiv 的查询没有正常返回") from e
        return arxiv_id(hit[1]) if hit else ""

    async def card(self, id_: str) -> dict:
        """贴了一个 arXiv 编号：标题和作者从它的摘要页取，顺便确认有这篇。"""
        page = (await self.get(f"https://arxiv.org/abs/{id_}")).decode("utf-8", "replace")
        meta = lambda name: [unescape(x) for x in re.findall(rf'<meta name="{name}" content="([^"]*)"', page)]
        if not (title := meta("citation_title")):
            raise PaperError("arXiv 上没有这个编号")
        names = [" ".join(reversed(n.split(", ", 1))) for n in meta("citation_author")]
        return {"title": " ".join(title[0].split())[:400], "authors": "、".join(names)[:300]}

    async def load(self, *, url: str = "", title: str = "") -> Source:
        """按顺序试，第一个读得通的就用。全都不行时，只要有一个是没连上，就当“以后再试”。"""
        id_, tried = arxiv_id(url), []
        if not id_:
            try:
                id_ = await self.find(title)
                if not id_:
                    tried.append(PaperError("arXiv 上没有标题一致的"))
            except PaperError as e:
                tried.append(e)
        for step, where in ((self._html, id_), (self._official, url), (self._pdf, f"https://arxiv.org/pdf/{id_}" if id_ else "")):
            try:
                if (src := await step(where)) is not None:
                    if not src.paper.version:
                        src.paper.version = "arXiv PDF" if "arxiv.org" in src.url else "正式版 PDF"
                    return src
            except PaperError as e:
                tried.append(e)
        if soft := next((e for e in tried if isinstance(e, Unreachable)), None):
            raise soft
        raise PaperError("没找到能直接读的全文：" + "；".join(dict.fromkeys(map(str, tried))) + "。手上有 PDF 的话，可以在“论文”页选它")

    async def _html(self, id_: str) -> Source | None:
        if not id_:
            return None
        url = f"https://arxiv.org/html/{id_}"
        page = await self.get(url)
        return Source(await asyncio.to_thread(parse_html, page.decode("utf-8", "replace")), url)

    async def _official(self, url: str) -> Source | None:
        pdf = official_pdf(url)
        host = urllib.parse.urlsplit(url or "").hostname
        if not pdf and host in ("www.usenix.org", "www.ndss-symposium.org"):       # 这两家的 PDF 地址要到介绍页上找
            page = (await self.get(url)).decode("utf-8", "replace")
            links = [urllib.parse.urljoin(url, unescape(x)) for x in re.findall(r'(?:href|content)="([^"]+\.pdf)"', page)]
            pdf = next((x for x in links if _allowed(x) and not re.search(r"slides|appendix|artifact|_ae\b", x, re.I)), "")
        return await self._pdf(pdf) if pdf else None

    async def _pdf(self, url: str) -> Source | None:
        if not url:
            return None
        data = await self.get(url)
        if not data.startswith(b"%PDF"):
            raise PaperError("官网给的不是 PDF")
        return Source(await asyncio.to_thread(parse_pdf, data), url, pdf=data)

    async def image(self, page: str, src: str) -> tuple[str, bytes] | None:
        """网页版里的一张图：(扩展名, 内容)。取不到、不认识的格式就不要，少一张图不影响笔记。"""
        try:
            data = await self.get(urllib.parse.urljoin(page, src))
        except PaperError:
            return None
        kind = image_kind(data)
        return (kind, data) if kind and len(data) <= MAX_IMAGE else None


def image_kind(data: bytes) -> str:
    head = data[:400].lstrip()
    return ("png" if head.startswith(b"\x89PNG") else "jpg" if head.startswith(b"\xff\xd8") else "gif" if head.startswith(b"GIF8")
            else "svg" if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:2000]) else "")
