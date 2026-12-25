"""个人安全方向 RSS / Atom 订阅解析与抓取（标准库 xml.etree + email.utils）。"""
import html
import re
import xml.etree.ElementTree as ET

from ...personal.daily.fetch import get_text, timestamp
from ...personal.daily.quarantine import RawItem

_HTML_TAG = re.compile(r"<[^>]+>")
ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}


def _strip_html(text: str) -> str:
    plain = html.unescape(_HTML_TAG.sub(" ", text or ""))
    return " ".join(plain.split())


def parse_rss_xml(xml_text: str, *, feed_title: str = "") -> list[dict]:
    """同时兼容 RSS 2.0 (<item>) 与 Atom (<entry>)，返回统一 RawItem 字典列表。"""
    root = ET.fromstring(xml_text)
    items: list[dict] = []

    # RSS 2.0
    channel = root.find("channel")
    if channel is not None or root.tag.lower().endswith("rss"):
        ch = channel if channel is not None else root
        ch_title = feed_title or " ".join((ch.findtext("title") or "").split())
        for el in ch.findall("item"):
            title = " ".join((el.findtext("title") or "").split())
            link = (el.findtext("link") or "").strip()
            guid = (el.findtext("guid") or link or title[:64]).strip()
            desc = _strip_html(el.findtext("description") or "")
            pub = timestamp(el.findtext("pubDate") or el.findtext("dc:date"))
            if not (title or desc):
                continue
            items.append(
                RawItem("rss", guid, link, title or guid, pub, desc, {"feed": ch_title, "platform": "安全RSS"}).to_dict()
            )
        return items

    # Atom
    entries = root.findall("a:entry", ATOM_NS) or root.findall("entry")
    ch_title = feed_title or " ".join((root.findtext("a:title", "", ATOM_NS) or root.findtext("title") or "").split())
    for el in entries:
        title = " ".join((el.findtext("a:title", "", ATOM_NS) or el.findtext("title") or "").split())
        link_el = el.find("a:link", ATOM_NS)
        if link_el is None:
            link_el = el.find("link")
        link = (link_el.attrib.get("href") if link_el is not None else "") or ""
        if not link and link_el is not None:
            link = (link_el.text or "").strip()
        ext_id = (el.findtext("a:id", "", ATOM_NS) or el.findtext("id") or link or title[:64]).strip()
        body = _strip_html(
            el.findtext("a:content", "", ATOM_NS)
            or el.findtext("a:summary", "", ATOM_NS)
            or el.findtext("content")
            or el.findtext("summary")
            or ""
        )
        pub = timestamp(
            el.findtext("a:published", "", ATOM_NS)
            or el.findtext("a:updated", "", ATOM_NS)
            or el.findtext("published")
            or el.findtext("updated")
        )
        if not (title or body):
            continue
        items.append(RawItem("rss", ext_id, link, title or ext_id, pub, body, {"feed": ch_title, "platform": "安全RSS"}).to_dict())
    return items


async def fetch_rss_feeds(urls: list[str], *, fetcher=None) -> list[dict]:
    return [it for url in urls for it in parse_rss_xml(await get_text(url, fetcher))]
