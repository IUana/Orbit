"""个人/学校只读邮箱抓取（D18 / RFC 3501）。

安全与协议铁律：
1. 只接入个人或学校账号，严禁填实习公司邮箱；
2. 登录后必须用 conn.select("INBOX", readonly=True) 只读打开——imaplib 发出的就是 EXAMINE 命令。
   imaplib 没有 examine() 方法（2026-12-08 真实环境报 Unknown IMAP4 command: 'examine'，之前的假对象掩盖了它）；
   严禁不带 readonly 的 select；
3. 拉取正文统一使用 conn.fetch(num, "(BODY.PEEK[])")，保证绝不触发 \\Seen 未读状态改变；
4. 邮件正文全部进入 quarantine.py 隔离分读器，不进主 Agent 上下文，不进 facts 抽取。
"""
import asyncio
import email
import email.header
import email.utils
import html
import imaplib
import re
from datetime import datetime, timezone

from . import RawItem

_HTML_TAG = re.compile(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", re.S | re.I)


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    parts = []
    for chunk, charset in email.header.decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _extract_body(msg) -> str:
    plain_parts, html_parts = [], []
    if msg.is_multipart():
        for part in msg.walk():
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            ctype = (part.get_content_type() or "").lower()
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = msg.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)
        elif isinstance(payload, str):
            plain_parts.append(payload)

    if plain_parts:
        return "\n".join(plain_parts).strip()
    if html_parts:
        raw_html = "\n".join(html_parts)
        return " ".join(html.unescape(_HTML_TAG.sub(" ", raw_html)).split())
    return ""


def _parse_date(date_hdr: str | None) -> float:
    if not date_hdr:
        return 0.0
    try:
        dt = email.utils.parsedate_to_datetime(date_hdr)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def imap_since(ts: float) -> str:
    """IMAP SINCE 只认 dd-Mon-yyyy（英文月份，不能用随系统 locale 变的 %b），而且按服务器时区的日期算：
    往前多放一天，精确的时间窗口由代码按 Date 头再筛一遍。"""
    d = datetime.fromtimestamp(ts - 86400, timezone.utc)
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


def fetch_unread_mails_sync(
    host: str,
    user: str,
    password: str,
    *,
    port: int = 993,
    limit: int = 10,
    imap_cls=None,
    since: float | None = None,
) -> list[dict]:
    """用 IMAP 只读模式（EXAMINE + BODY.PEEK[]）拉取未读邮件，支持注入 FakeIMAP 测试。

    since：只要这个时间之后收到的（早报传“过去 24 小时”）。只读打开不会把邮件标成已读，
    不加这个窗口，几个月前没点开的邮件每天都会被重新拉进早报（12-10 实机反馈）。"""
    if not (host and user and password):
        return []
    factory = imap_cls or imaplib.IMAP4_SSL
    conn = factory(host, port)
    items: list[dict] = []
    try:
        conn.login(user, password)
        status, _ = conn.select("INBOX", readonly=True)   # = EXAMINE，只读
        if status != "OK":
            return []
        criterion = f"(UNSEEN SINCE {imap_since(since)})" if since else "UNSEEN"
        status, data = conn.search(None, criterion)
        if status != "OK" or not data or not data[0]:
            return []
        nums = data[0].split()[-limit:]
        for num in reversed(nums):
            f_status, msg_data = conn.fetch(num, "(BODY.PEEK[])")
            if f_status != "OK" or not msg_data:
                continue
            raw_bytes = None
            for part in msg_data:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                    raw_bytes = bytes(part[1])
                    break
            if not raw_bytes:
                continue
            msg = email.message_from_bytes(raw_bytes)
            subject = _decode_header(msg.get("Subject")) or "（无主题）"
            sender = _decode_header(msg.get("From"))
            msg_id = (msg.get("Message-ID") or "").strip() or f"imap:{num.decode(errors='ignore')}:{subject[:24]}"
            ts = _parse_date(msg.get("Date"))
            if since and ts and ts < since:      # SINCE 只精确到日，这里按 Date 头卡准
                continue
            body = _extract_body(msg)
            items.append(
                RawItem(
                    source="mail",
                    ext_id=msg_id,
                    url="",
                    title=subject,
                    published=ts,
                    body=f"发件人: {sender}\n{body}".strip(),
                    extra={"from": sender},
                ).to_dict()
            )
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return items


async def fetch_unread_mails(
    host: str,
    user: str,
    password: str,
    *,
    port: int = 993,
    limit: int = 10,
    imap_cls=None,
    since: float | None = None,
) -> list[dict]:
    return await asyncio.to_thread(
        fetch_unread_mails_sync, host, user, password, port=port, limit=limit, imap_cls=imap_cls, since=since
    )
