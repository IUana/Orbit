"""GitHub 本周涨星最快的项目（D87）：读趋势页的周榜，每天读一次，最多写一条。

趋势页没有公开接口，只能读网页：每天一次、不登录、不带任何个人信息；改版后认不出来就报“没取到”，不要去绕任何限制。
不用搜索接口按星数找新项目：12-27 量过，前 50 个里 13 个的 fork 不到星数的 2%，像刷出来的；也看不出老项目这周涨了多少。
"""
import html
import logging
import math
import re

from ...personal.daily.fetch import get_text
from .sources import Item

log = logging.getLogger("myagent.feed")
SOURCE, NAME = "github", "GitHub"
TRENDING = "https://github.com/trending?since=weekly"
README = "https://api.github.com/repos/{}/readme"         # 官方接口，不登录每小时 60 次；只给选中的那一个取
RAW = {"Accept": "application/vnd.github.raw+json"}
MIN_FORKS = 0.02          # fork 不到星数的 2% 当作刷星，不写。12-27 的周榜 15 个里最低的是 3.2%
README_CHARS = 12_000     # 讨论时最多读这么多，和网页一样；写短文时分读器自己只取前 4000 字
_REPO = re.compile(r'href="/([A-Za-z0-9-]+/[A-Za-z0-9._-]+)/stargazers"')
_DESC = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S)
_WEEK = re.compile(r"([\d,]+)\s+stars? this week")
_TAG = re.compile(r"<[^>]+>")
_NOISE = re.compile(r"```.*?```|<!--.*?-->|!\[[^\]]*\]\([^)]*\)|</?[a-zA-Z][^<>]{0,1000}>", re.S)      # 代码块、注释、图片和徽章、HTML 标签
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _count(block: str, link: str) -> int:
    m = re.search(link + r'"[^>]*>.*?</svg>\s*([\d,]+)', block, re.S)
    return int(m[1].replace(",", "")) if m else 0


def parse(page: str, now: float) -> list[Item]:
    """周榜 → 条目。一个都认不出来就是页面改版了，抛错让动态页写“没取到”，不要悄悄变成没有。"""
    out, seen = [], 0
    for block in page.split("<article")[1:]:
        repo, week = _REPO.search(block), _WEEK.search(block)
        if not (repo and week):
            continue
        seen += 1
        name, week = repo[1], int(week[1].replace(",", ""))
        stars, forks = _count(block, "/stargazers"), _count(block, "/forks")
        if week <= 0 or forks < stars * MIN_FORKS:
            continue
        desc = _DESC.search(block)
        # 每周涨 1000 → 1.5，3000 → 2.2，1 万以上 → 3：和别的来源的底分放在一起能比
        quality = max(0.0, min(3.0, 1.5 * math.log10(week) - 3))
        out.append(Item(SOURCE, name, f"https://github.com/{name}", name, " ".join(html.unescape(_TAG.sub(" ", desc[1])).split()) if desc else "",
                        now, NAME, "repo", quality, f"这周在 {NAME} 上涨了 {week:,} 星，共 {stars:,} 星"))
    if not seen:
        raise ValueError("认不出 GitHub 趋势页，可能改版了")
    return out


async def fetch(now: float, fetcher=None) -> list[Item]:
    return parse(await get_text(TRENDING, fetcher), now)


async def readme(repo: str, fetcher=None) -> str:
    """项目自己写的介绍，去掉代码、图片和标签。是外部原文，只给分读器看；读不到给空字符串。"""
    try:
        text = await get_text(README.format(repo), fetcher, headers=RAW)
    except Exception as e:
        log.info("readme not readable: %s", type(e).__name__)
        return ""
    lines = (" ".join(x.split()) for x in _LINK.sub(r"\1", _NOISE.sub(" ", text[:200_000])).split("\n"))
    return "\n".join(x for x in lines if x)[:README_CHARS + 1]          # 多留一个字，讨论时才知道有没有截断
