"""动态的来源：AI HOT（精选）、follow-builders（推文、播客、博客）、用户自己的 RSS。

三个都是只读、免登录的公开接口，一天各取三次。取回来的都整理成 Item：body 是外部原文，只给隔离分读器看（不变量 7）；
quality 是代码按来源自己的信号给的底分，大致 0–3 分，三个来源放在一起能比。
AI HOT 的数据只准个人非商业使用，不能转发或存成历史库（https://aihot.news/terms），所以只留本机、30 天清掉（posts.purge）。
"""
import asyncio
import json
import math
import re
import urllib.parse
from dataclasses import dataclass

from ...personal.daily.fetch import get_text, timestamp
from .builders import fetch_builders
from .rss import fetch_rss_feeds

AIHOT_URL = "https://aihot.news/api/v1/items?mode=selected&window=7d&limit=100"
AIHOT_HEADERS = {"User-Agent": "aihot-api/2.0.0", "Accept-Encoding": "gzip"}      # 接口要求：不开压缩会回 406
AIHOT_KINDS = {"ai-models": "model", "ai-products": "product", "industry": "industry", "paper": "paper", "tip": "tutorial", "opinion": "opinion"}
NAMES = {"aihot": "AI HOT", "builders": "follow-builders", "rss": "RSS"}
MIN_TWEET = 60            # 去掉链接和 @ 之后的字数。“INSANE”“extremely sick”这类转发没有内容可写
_NOISE = re.compile(r"https?://\S+|@\w+")
_X_AUTHOR = re.compile(r"^X：(.+?)(?:（.*）)?\s*\((@\w+)\)$")


@dataclass
class Item:
    source: str            # aihot / x / podcast / blog / rss
    ext_id: str
    url: str
    title: str
    body: str
    published: float
    author: str            # 谁写的 / 哪个站，“少看这个来源”按它记
    kind: str              # 页面上的分类图标
    quality: float
    note: str              # 底分的依据，写进“为什么给我看”
    via: str = ""          # AI HOT 上这一条的地址，按它的条款留着


def canonical(url: str) -> str:
    """同一个网页的不同写法变成一样，用来判重。"""
    u = urllib.parse.urlsplit(url.strip())
    host = (u.hostname or "").removeprefix("www.").removeprefix("mobile.").replace("twitter.com", "x.com")
    query = [(k, v) for k, v in urllib.parse.parse_qsl(u.query) if not k.lower().startswith("utm_") and k.lower() not in ("ref", "source")]
    return f"{host}{u.path.rstrip('/')}" + (f"?{urllib.parse.urlencode(query)}" if query else "") if host else ""


def _author(name: str) -> str:
    """AI HOT 的“X：Ado Kukic（……） (@adocomplete)”和 follow-builders 的写法统一，同一个人才对得上。"""
    name = " ".join(name.split())
    m = _X_AUTHOR.match(name)
    return (f"{m[1]} ({m[2]})" if m else name.removesuffix("（RSS）"))[:60]


def parse_aihot(data: dict) -> list[Item]:
    out = []
    for it in data.get("items") or []:
        links, score = it.get("links") or {}, float(it.get("score") or 0)
        body = "\n".join(filter(None, [it.get("summary"), f"推荐理由：{it['reason']}" if it.get("reason") else ""]))
        out.append(Item("aihot", str(it["id"]), str(links.get("original") or ""), str(it.get("title") or ""), body,
                        timestamp(it.get("publishedAt") or it.get("discoveredAt")), _author(str((it.get("source") or {}).get("name") or "AI HOT")),
                        AIHOT_KINDS.get(it.get("category"), "industry"), score / 20 - 1.5, f"AI HOT 给了 {score:.0f} 分", str(links.get("aihot") or "")))
    return out


def from_raw(raw: dict) -> Item | None:
    """builders / rss 解析出来的一条 → Item；没什么可写的返回 None。"""
    extra, source = raw["extra"], raw["source"]
    make = lambda author, kind, quality, note: Item(source, raw["ext_id"], raw["url"], raw["title"], raw["body"], raw["published"],
                                                    _author(author), kind, quality, note)
    if source == "x":
        text = raw["body"].partition("\n")[2]
        if text.startswith("@") or len(_NOISE.sub("", text).strip()) < MIN_TWEET:       # @ 开头是回复别人，离开上下文看不懂
            return None
        likes, handle = int(extra.get("likes") or 0), extra.get("handle")
        author = f"{extra['author']} (@{handle.lstrip('@')})" if handle else extra["author"]
        return make(author, "opinion", min(3.0, 0.7 * math.log10(likes + 1)), f"X 上有 {likes} 个赞")
    if source == "podcast":
        return make(extra.get("author") or "播客", "podcast", 2.0, "follow-builders 收录的播客")
    if source == "blog":
        return make(extra.get("author") or "博客", "article", 2.2, "follow-builders 收录的博客")
    return make(extra.get("feed") or urllib.parse.urlsplit(raw["url"]).hostname or "RSS", "rss", 1.8, "来自你订阅的 RSS")


async def fetch(cfg: dict, fetcher=None) -> tuple[list[Item], list[str], int]:
    """返回 (条目, 没取到的来源, 开着几个来源)。一个来源取不到只少它那一份。"""
    async def aihot():
        return parse_aihot(json.loads(await get_text(AIHOT_URL, fetcher, headers=AIHOT_HEADERS)))

    async def raw(coro):
        return [x for x in map(from_raw, await coro) if x]

    jobs = {"aihot": aihot} if cfg["aihot"] else {}
    if cfg["builders"]:
        jobs["builders"] = lambda: raw(fetch_builders(fetcher=fetcher))
    for url in cfg["feeds"]:                  # 每个订阅源单独取：一个坏了不连累别的
        jobs[f"rss {url}"] = lambda url=url: raw(fetch_rss_feeds([url], fetcher=fetcher))
    got = await asyncio.gather(*(fn() for fn in jobs.values()), return_exceptions=True)
    items, failed = [], []
    for name, res in zip(jobs, got):
        if isinstance(res, Exception):
            failed.append(NAMES.get(name, name))
        else:
            items += res
    return items, failed, len(jobs)
