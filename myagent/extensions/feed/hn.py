"""近 30 天热议：拿话题的英文词去 Hacker News 搜标题，挑一条讨论得最多的。每天最多写一条。

走 Algolia 的公开搜索接口（免登录、只读）。送出去的只有 focus.clean_term 放行的英文词。
"""
import asyncio
import html
import json
import logging
import math
import re
import urllib.parse

from ...personal.daily.fetch import get_text, timestamp
from ...personal.daily.interests import match_topic
from .pick import Topic
from .sources import Item

log = logging.getLogger("myagent.feed")
NAME = "Hacker News"
API = "https://hn.algolia.com/api/v1"
THREAD = "https://news.ycombinator.com/item?id="
DAYS = 30
MIN_POINTS = 50
MAX_SEARCHES = 12
COMMENTS, COMMENT_CHARS = 6, 600        # 只看讨论最多的几条：分读器一次读 4000 字


async def search(topics: list[Topic], now: float, fetcher=None) -> list[tuple[Topic, Item]]:
    """每个词搜一次，返回 [(话题, 条目)]，同一条只算给第一个话题。全都搜不了才抛错。"""
    words = list({w.lower(): (t, w) for t in reversed(topics) for w in reversed(t.terms)}.values())[::-1][:MAX_SEARCHES]

    async def one(word):
        q = {"tags": "story", "query": word, "restrictSearchableAttributes": "title", "typoTolerance": "false", "hitsPerPage": 20,
             "numericFilters": f"created_at_i>{int(now - DAYS * 86400)},points>={MIN_POINTS}"}
        return json.loads(await get_text(f"{API}/search?{urllib.parse.urlencode(q)}", fetcher))["hits"]
    got = await asyncio.gather(*(one(w) for _, w in words), return_exceptions=True)
    if errors := [g for g in got if isinstance(g, Exception)]:
        log.warning("hacker news search failed: %r", errors[0])
        if len(errors) == len(got):
            raise errors[0]
    out = {}
    for (topic, word), hits in zip(words, got):
        for h in hits if isinstance(hits, list) else []:
            title = str(h.get("title") or "")
            if match_topic(word, title):              # 搜索会按前缀匹配：搜 Redis 会带出 rediscover
                out.setdefault(str(h["objectID"]), (topic, _item(h, title)))
    return list(out.values())


def _item(h: dict, title: str) -> Item:
    points, comments, thread = int(h.get("points") or 0), int(h.get("num_comments") or 0), THREAD + str(h["objectID"])
    url = str(h.get("url") or "")
    # 100 → 1.5，300 → 2.2，1000 以上 → 3：和别的来源的底分放在一起能比
    quality = max(0.0, min(3.0, 1.5 * math.log10(points + comments + 1) - 1.5))
    return Item("hn", str(h["objectID"]), url if url.startswith("https://") else thread, title, "", timestamp(h.get("created_at")), NAME, "hot",
                quality, f"近 30 天在 {NAME} 上有 {points} 分、{comments} 条评论", thread)


def _size(c: dict) -> int:
    return 1 + sum(_size(x) for x in c.get("children") or [])


async def discussion(ext_id: str, fetcher=None) -> str:
    """发帖人写的话，加上回复最多的几条一级评论。是外部原文，只给分读器看。"""
    d = json.loads(await get_text(f"{API}/items/{urllib.parse.quote(ext_id)}", fetcher))
    plain = lambda s: " ".join(re.sub(r"<[^>]+>", " ", html.unescape(str(s or ""))).split())
    top = sorted((c for c in d.get("children") or [] if c.get("text")), key=_size, reverse=True)[:COMMENTS]
    return "\n".join(filter(None, [plain(d.get("text"))[:COMMENT_CHARS], *(f"- {plain(c['text'])[:COMMENT_CHARS]}" for c in top)]))
