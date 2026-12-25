"""各数据源共用的两件小事：只读下载一段文本、把各种写法的时间变成时间戳。"""
import asyncio
import email.utils
import inspect
import urllib.request
from datetime import datetime, timezone


def _open(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read()


async def get_text(url: str, fetcher=None) -> str:
    """fetcher(url) 由测试注入，同步异步、返回 str 还是 bytes 都行。"""
    res = await asyncio.to_thread(_open, url) if fetcher is None else fetcher(url)
    res = await res if inspect.isawaitable(res) else res
    return res.decode("utf-8", errors="replace") if isinstance(res, bytes) else res


def timestamp(text: str | None) -> float:
    """RFC 2822（RSS、邮件）或 ISO 8601；没写时区按 UTC，认不出给 0。"""
    for parse in (lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")), email.utils.parsedate_to_datetime):
        try:
            dt = parse(str(text or "").strip())
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        except (TypeError, ValueError):
            continue
    return 0.0
