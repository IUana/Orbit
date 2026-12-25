"""读一篇公开网页的正文。只取文字，交给隔离分读器；读不到返回空串，由调用方退回摘要。

地址来自外部来源，所以只读 https 的正经域名、每次跳转都重新检查；证书由 urllib 校验，内网服务拿不出别人域名的证书，跳不进去。
不登录、不带 cookie、不绕反爬：被拒绝就当读不到（X 一律读不到，12-25 实测 11 条全失败）。
"""
import asyncio
import gzip
import inspect
import io
import ipaddress
import logging
import re
import socket
import urllib.parse
import urllib.request
from html.parser import HTMLParser

log = logging.getLogger("myagent.feed")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Orbit; personal reader)", "Accept": "text/html", "Accept-Encoding": "gzip"}
MAX_BYTES = 3_000_000
MIN_CHARS = 200                   # 比这还短的多半是登录页、验证页或要跑脚本才有内容
UNREADABLE = ("x.com", "twitter.com", "youtube.com", "youtu.be")          # 播客给的是 YouTube 频道页，读到的只有页脚
# 代理软件（fake-ip 模式）给域名分的虚拟地址，两段都是保留给测试的，不是内网。不放行的话，开着这类软件的电脑一篇都读不到
FAKE_IPS = tuple(map(ipaddress.ip_network, ("198.18.0.0/15", "2001:2::/48")))
_BLOCK = {"p", "li", "h1", "h2", "h3", "h4", "pre", "blockquote", "td"}
_SKIP = {"script", "style", "nav", "header", "footer", "aside", "svg", "noscript", "form", "button"}


def allowed(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or "").lower()
        if u.scheme != "https" or u.username or u.password or u.port not in (None, 443) or not re.search(r"\.[a-z][a-z0-9-]*$", host):
            return False
        if host.removeprefix("www.").removeprefix("mobile.") in UNREADABLE:
            return False
        ips = {ipaddress.ip_address(a[4][0].split("%")[0]) for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except (ValueError, OSError):
        return False
    return bool(ips) and all(ip.is_global or any(ip in net for net in FAKE_IPS) for ip in ips)


class _Redirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl):
            raise ValueError("跳转到了不能读的地址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str) -> str:
    if not allowed(url):
        return ""
    with urllib.request.build_opener(_Redirects).open(urllib.request.Request(url, headers=HEADERS), timeout=15) as r:
        if r.headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
            return ""
        data = r.read(MAX_BYTES)
        if r.headers.get("Content-Encoding") == "gzip":
            data = gzip.GzipFile(fileobj=io.BytesIO(data)).read(MAX_BYTES)       # 限的是解开之后的大小
        return data.decode(r.headers.get_content_charset() or "utf-8", "replace")


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = self.block = 0
        self.out: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.skip += tag in _SKIP
        self.block += tag in _BLOCK

    def handle_endtag(self, tag):
        if tag in _SKIP and self.skip:
            self.skip -= 1
        elif tag in _BLOCK and self.block:
            self.block -= 1
            self.out.append("\n")

    def handle_data(self, data):
        if self.block and not self.skip:
            self.out.append(data)


def text_of(page: str) -> str:
    p = _Text()
    p.feed(page)
    lines = (" ".join(x.split()) for x in "".join(p.out).split("\n"))
    return "\n".join(x for x in lines if x)


async def read_page(url: str, fetcher=None) -> str:
    """fetcher(url) → HTML，由测试注入。"""
    try:
        page = await asyncio.to_thread(_open, url) if fetcher is None else fetcher(url)
        text = text_of(await page if inspect.isawaitable(page) else page)
    except Exception as e:
        log.info("page not readable: %s", type(e).__name__)
        return ""
    return text if len(text) >= MIN_CHARS else ""
