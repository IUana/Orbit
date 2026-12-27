"""写一批动态：取数 → 打分挑选 → 隔离分读 → 写成短文 → 存。每天第一批再加一条近 30 天热议，读一次 GitHub 周榜。

外部原文只进隔离分读器（不变量 7）；写短文的模型没有工具，只看到分读后的摘要，写出来的字段再限长、隐去链接。
"""
import asyncio
import logging
from dataclasses import replace

from ...llm import parse_json
from ...personal.daily.quarantine import PHISHING, quarantine_item, scrub_line
from . import focus, github, hn, sources
from .pick import FLOOR, FRESH, pick, rate
from .posts import DAY
from .reader import read_page

log = logging.getLogger("myagent.feed")
EMBEDDED = 24             # 只给分数靠前的算向量：后面的反正挑不上
HOT_KV = "feed_hot"       # {day: 哪天写过热议, used: {话题: 时间}}
HOT_TRIES = 6             # 热议里前几条都已经写过，就不往下找了
REPO_KV = "feed_repo_day" # 哪天读过 GitHub 周榜：一天只读一次，选出来的那个没挤进这一批就等明天
REPO_TRIES = 5            # 前几个都已经写过，就不往下找了
PROMPT = """你在给用户的动态页写短文。下面每条都已经过隔离分读，只根据给出的内容写，不补充、不猜测：
- title：一句话说清谁做了什么或说了什么，不超过 32 个字；人名、产品名、技术名词可以保留英文
- body：1 到 3 句中文，40 到 110 字，写具体内容；不重复标题，不写“值得关注”“附上了链接”“发帖称”这类空话
- 标了“近 30 天热议”的：body 先说原文讲什么，再说大家主要在争什么、怎么看，60 到 160 字
- 标了“GitHub 本周热门项目”的：title 写项目名和它做什么；body 写它解决什么问题、怎么用、和别的做法有什么不同（没提到就不写）；不写星数，也不写成刚发布、刚开源：上榜的常常是老项目
- topic：这条讲的话题，2 到 8 个字的名词，比如“智能体安全”“模型评测”“融资”
严格输出 JSON：{"posts": [{"i": 0, "title": "...", "body": "...", "topic": "..."}]}

"""


class FeedError(Exception):
    """这一批写不成：文本直接显示在动态页上。"""


async def write_batch(posts, clock, cfg: dict, *, quarantine_llm, llm, embedder=None, fetcher=None) -> dict:
    """返回 {n, failed}。一条都没有值得写的也算写成了。"""
    if not (cfg["aihot"] or cfg["builders"] or cfg["hn"] or cfg["github"] or cfg["feeds"]):
        raise FeedError("动态的来源全关了，在设置页的 feed.toml 里打开")
    try:
        await focus.name_goals(llm, posts.store)
    except Exception as e:                    # 取不到词，这一批就先不管目标
        log.warning("feed goal terms failed: %r", e)
    now, taste, lately = clock.time(), posts.taste(), posts.authors(DAY)
    (items, failed, total), (hot, tried, error), (repo, asked, broke) = await asyncio.gather(
        sources.fetch(cfg, fetcher), _hot(posts, clock, taste, embedder, fetcher) if cfg["hn"] else _nothing(),
        _repo(posts, clock, taste, embedder, fetcher) if cfg["github"] else _nothing())
    failed += [name for name, e in ((hn.NAME, error), (github.NAME, broke)) if e]
    if (total + tried + asked) and len(failed) == total + tried + asked:
        raise FeedError(f"来源都没取到（{'、'.join(failed)}），可能是网络不通")
    # 推文常常一串好几条，后面几条单独看没内容：同一个人一天只出一条
    fresh = [it for it in items if now - FRESH <= it.published <= now + 3600 and not posts.known(it.source, it.ext_id)
             and not (it.source == "x" and it.author in lately)]
    cands = sorted(filter(None, (rate(it, taste, now) for it in fresh)), key=lambda c: -c.score)[:EMBEDDED]
    await _embed(embedder, cands)
    chosen = pick([c for c in cands if not posts.merge(c)] + ([repo] if repo else []), first=hot)
    read = await asyncio.gather(*(_read_hot(quarantine_llm, c, fetcher) if c is hot else _read_repo(quarantine_llm, c, fetcher) if c is repo else
                                  quarantine_item(quarantine_llm, source=c.item.source, title=c.item.title, raw_body=c.item.body or c.item.title)
                                  for c in chosen), return_exceptions=True)
    for c, q in zip(chosen, read):
        if isinstance(q, Exception):
            log.warning("feed quarantine failed for %s: %r", c.item.ext_id, q)
    ready = [(c, q) for c, q in zip(chosen, read) if not isinstance(q, Exception) and q["category"] not in PHISHING and q["summary"]]
    if chosen and not ready and all(isinstance(q, Exception) for q in read):
        raise FeedError("模型没有回应，这一批没写成")
    texts = await _digest(llm, [q for _, q in ready], [c.item.title for c, _ in ready])
    for (c, q), t in zip(ready, texts):
        posts.add(c, {**t, "injection": q["injection"]}, now)
        if c is hot:
            posts.store.kv_set(HOT_KV, {"day": f"{clock.now():%Y-%m-%d}", "used": {**posts.store.kv_get(HOT_KV, {}).get("used", {}), c.hits[0].name: now}})
    if asked and not broke:
        posts.store.kv_set(REPO_KV, f"{clock.now():%Y-%m-%d}")
    posts.purge()
    return {"n": len(ready), "failed": failed}


async def _embed(embedder, cands: list):
    if embedder is None or not cands:
        return
    try:
        for c, v in zip(cands, await embedder.embed([f"{c.item.title}\n{c.item.body[:300]}" for c in cands])):
            c.vec = v
    except Exception as e:                    # 向量服务不通就只按网址判重
        log.warning("feed embedding failed: %r", e)


# ---------------- 近 30 天热议 ----------------
async def _nothing():
    return None, 0, None


async def _hot(posts, clock, taste, embedder, fetcher):
    """今天的那一条热议 → (候选, 搜没搜, 出的错)。写过就不再搜；几个话题轮着来，三天内写过的话题往后排。"""
    past, now = posts.store.kv_get(HOT_KV, {}), clock.time()
    topics = [t for t in taste.focus if t.terms]
    if not topics or past.get("day") == f"{clock.now():%Y-%m-%d}" or hn.NAME in taste.less_authors:
        return None, 0, None
    try:
        found = await hn.search(topics, now, fetcher)
    except Exception as e:
        return None, 1, e
    recent = {name for name, at in past.get("used", {}).items() if now - at < 3 * DAY}
    cands = []
    for topic, it in found:
        # 热议本来就是攒了一阵的，不按发布时间扣分
        if not posts.known(it.source, it.ext_id) and (c := rate(it, taste, it.published)) and c.score >= FLOOR:
            c.hits = [topic]
            c.more = [replace(it, url=it.via)] if it.url != it.via else []        # 讨论页也列上
            cands.append(c)
    cands = sorted(cands, key=lambda c: (c.hits[0].name in recent, -c.score))[:HOT_TRIES]
    await _embed(embedder, cands)
    return next((c for c in cands if not posts.merge(c)), None), 1, None


async def _read_hot(llm, c, fetcher) -> dict:
    """原文和评论区分开过分读器，再拼成一段摘要；原文读不到就只写讨论。"""
    page, talk = await asyncio.gather(read_page(c.item.url, fetcher) if c.item.url != c.item.via else _empty(), hn.discussion(c.item.ext_id, fetcher))
    parts = [(label, body) for label, body in (("原文", page), ("评论区", talk)) if body]
    if not parts:
        return {"category": "other", "summary": "", "injection": False}
    got = await asyncio.gather(*(quarantine_item(llm, source=f"{hn.NAME} {label}", title=c.item.title, raw_body=body) for label, body in parts))
    bad = next((q["category"] for q in got if q["category"] in PHISHING), None)
    return {"category": bad or "hot", "injection": any(q["injection"] for q in got),
            "summary": "（近 30 天热议）" + " ".join(f"{label}：{q['summary']}" for (label, _), q in zip(parts, got) if q["summary"])}


async def _empty() -> str:
    return ""


# ---------------- GitHub 周榜 ----------------
async def _repo(posts, clock, taste, embedder, fetcher):
    """今天的周榜里选一个 → (候选, 读没读, 出的错)。先看命不命中关注话题，再看涨了多少；选出来的要和别的来源一起排，不保证能上。"""
    if posts.store.kv_get(REPO_KV) == f"{clock.now():%Y-%m-%d}" or github.NAME in taste.less_authors:
        return None, 0, None
    now = clock.time()
    try:
        found = await github.fetch(now, fetcher)
    except Exception as e:
        log.warning("github trending failed: %r", e)
        return None, 1, e
    rated = filter(None, (rate(it, taste, now) for it in found if not posts.known(it.source, it.ext_id)))
    cands = sorted((c for c in rated if c.score >= FLOOR), key=lambda c: (not c.hits, -c.score))[:REPO_TRIES]
    await _embed(embedder, cands)
    return next((c for c in cands if not posts.merge(c)), None), 1, None


async def _read_repo(llm, c, fetcher) -> dict:
    """一句话简介加 README 一起分读；README 读不到就只靠简介。"""
    body = "\n".join(filter(None, [c.item.body, await github.readme(c.item.ext_id, fetcher)]))
    q = await quarantine_item(llm, source=f"{github.NAME} 项目的介绍", title=c.item.title, raw_body=body or c.item.title)
    return {**q, "summary": q["summary"] and f"（GitHub 本周热门项目）{q['summary']}"}


async def _digest(llm, read: list[dict], titles: list[str]) -> list[dict]:
    """写不出来就用原标题和分读摘要兜底：宁可平淡，不能缺。"""
    if not read:
        return []
    out = [{"title": scrub_line(t, 80), "body": q["summary"], "topic": ""} for q, t in zip(read, titles)]
    try:
        raw = await llm.complete([{"role": "user", "content": PROMPT + "\n".join(f"{i}. {q['summary']}" for i, q in enumerate(read))}], json_mode=True)
        for p in parse_json(raw).get("posts") or []:
            if isinstance(p, dict) and p.get("i") in range(len(out)):
                got = {"title": scrub_line(p.get("title"), 80), "body": scrub_line(p.get("body"), 400), "topic": scrub_line(p.get("topic"), 12)}
                out[p["i"]].update({k: v for k, v in got.items() if v})
    except Exception as e:
        log.warning("feed digest failed, using fallback: %r", e)
    return out
