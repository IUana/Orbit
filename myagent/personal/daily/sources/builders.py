"""follow-builders 公开 feed 解析与抓取（D17：仅限本地自用，不分发）。

支持三类公开 JSON feed：
- feed-x.json      -> source="x"
- feed-podcasts.json -> source="podcast"
- feed-blogs.json  -> source="blog"
"""
import asyncio
import inspect
import json
import urllib.request
from datetime import datetime, timezone

from . import RawItem

FOLLOW_BUILDERS_URLS = {
    "x": "https://github.com/zarazhangrui/follow-builders/raw/refs/heads/main/feed-x.json",
    "podcast": "https://github.com/zarazhangrui/follow-builders/raw/refs/heads/main/feed-podcasts.json",
    "blog": "https://github.com/zarazhangrui/follow-builders/raw/refs/heads/main/feed-blogs.json",
}


def _parse_iso(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _extract_list(data, *keys) -> list:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for k in keys:
        if isinstance(data.get(k), list):
            return data[k]
    for v in data.values():
        if isinstance(v, list):
            return v
    return []


def parse_builders_feed(kind: str, data: dict | list) -> list[dict]:
    """将 follow-builders 的 JSON 响应解析为统一的 RawItem 字典列表。"""
    items: list[dict] = []
    if kind == "x":
        entries = _extract_list(data, "x", "accounts", "builders", "items", "tweets")
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            tweets = entry.get("tweets")
            if isinstance(tweets, list):
                author = entry.get("name") or entry.get("handle") or ""
                handle = entry.get("handle") or ""
                for tw in tweets:
                    if not isinstance(tw, dict):
                        continue
                    text = " ".join(str(tw.get("text") or "").split())
                    ext_id = str(tw.get("id") or tw.get("url") or text[:48])
                    url = str(tw.get("url") or "")
                    who = f"{author} ({handle})".strip() if author else (handle or "Builder")
                    title = f"{who}: {text[:72]}"
                    pub = _parse_iso(tw.get("createdAt") or tw.get("publishedAt"))
                    body = f"作者: {who} | 平台: X\n{text}"
                    items.append(RawItem("x", ext_id, url, title, pub, body,
                                         {"author": author or handle, "handle": handle, "platform": "X"}).to_dict())
            elif "text" in entry:
                text = " ".join(str(entry.get("text") or "").split())
                ext_id = str(entry.get("id") or entry.get("url") or text[:48])
                url = str(entry.get("url") or "")
                author = entry.get("name") or entry.get("handle") or "Builder"
                handle = entry.get("handle") or ""
                body = f"作者: {author} | 平台: X\n{text}"
                items.append(
                    RawItem("x", ext_id, url, f"{author}: {text[:72]}",
                            _parse_iso(entry.get("createdAt")), body,
                            {"author": author, "handle": handle, "platform": "X"}).to_dict()
                )
        return items

    if kind == "podcast":
        entries = _extract_list(data, "podcasts", "episodes", "items")
        for ep in entries:
            if not isinstance(ep, dict):
                continue
            title = " ".join(str(ep.get("title") or "").split())
            url = str(ep.get("url") or "")
            ext_id = str(ep.get("guid") or ep.get("id") or url or title[:48])
            show = " ".join(str(ep.get("podcast") or ep.get("show") or ep.get("channel") or ep.get("author") or "").split())
            raw_body = str(ep.get("transcript") or ep.get("summary") or ep.get("description") or "")
            prefix = f"播客: {show} | 平台: 播客\n" if show else "平台: 播客\n"
            pub = _parse_iso(ep.get("publishedAt") or ep.get("createdAt"))
            items.append(RawItem("podcast", ext_id, url, title or ext_id, pub, f"{prefix}{raw_body}",
                                 {"author": show, "platform": "播客"}).to_dict())
        return items

    if kind == "blog":
        entries = _extract_list(data, "blogs", "posts", "articles", "items")
        for post in entries:
            if not isinstance(post, dict):
                continue
            title = " ".join(str(post.get("title") or "").split())
            url = str(post.get("url") or "")
            ext_id = str(post.get("id") or post.get("guid") or url or title[:48])
            author = " ".join(str(post.get("author") or post.get("blog") or post.get("site") or "").split())
            raw_body = str(post.get("content") or post.get("summary") or post.get("text") or "")
            prefix = f"作者/站点: {author} | 平台: 博客\n" if author else "平台: 博客\n"
            pub = _parse_iso(post.get("publishedAt") or post.get("createdAt"))
            items.append(RawItem("blog", ext_id, url, title or ext_id, pub, f"{prefix}{raw_body}",
                                 {"author": author, "platform": "博客"}).to_dict())
        return items

    raise ValueError(f"未知的 builder feed 类型: {kind}")


def _urlopen_json(url: str) -> dict | list:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


async def fetch_builders(enabled: bool = True, *, fetcher=None) -> list[dict]:
    """抓取 follow-builders 三类公开 feed；支持注入 fetcher(kind, url) 离线测试。"""
    if not enabled:
        return []
    out: list[dict] = []
    for kind, url in FOLLOW_BUILDERS_URLS.items():
        if fetcher is None:
            data = await asyncio.to_thread(_urlopen_json, url)
        else:
            res = fetcher(kind, url)
            data = await res if inspect.isawaitable(res) else res
            if isinstance(data, (str, bytes)):
                data = json.loads(data)
        out.extend(parse_builders_feed(kind, data))
    return out
