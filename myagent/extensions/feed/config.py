"""动态的来源配置：PA_HOME/feed.toml。

    [aihot]
    enabled = true
    [builders]
    enabled = true
    [hackernews]
    enabled = true
    [github]
    enabled = true
    [rss]
    feeds = ["https://example.com/feed.xml"]
"""
import json
import tomllib
from pathlib import Path

from ...personal.settings import atomic_write

FILE = "feed.toml"


def _table(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _section(data: dict, name: str) -> dict:
    return data[name] if isinstance(data.get(name), dict) else {}


def _feeds(data: dict) -> list[str]:
    feeds = _section(data, "rss").get("feeds") or data.get("rss_feeds")
    return [u.strip() for u in feeds if isinstance(u, str) and u.strip()] if isinstance(feeds, list) else []


def load(home: Path) -> dict:
    data = _table(Path(home) / FILE)
    on = lambda name: _section(data, name).get("enabled") is not False
    return {"aihot": on("aihot"), "builders": on("builders"), "hn": on("hackernews"), "github": on("github"), "feeds": _feeds(data)}


def carry_over(home: Path):
    """D84 之前，follow-builders 的开关和 RSS 写在论文的 sources.toml 里：第一次照抄过来，用户订阅过的源不能丢。"""
    path = Path(home) / FILE
    if path.is_file():
        return
    old = _table(Path(home) / "sources.toml")
    feeds, off = _feeds(old), _section(old, "builders").get("enabled", old.get("builders_enabled")) is False
    if feeds or off:
        atomic_write(path, f"[builders]\nenabled = {str(not off).lower()}\n\n[rss]\nfeeds = {json.dumps(feeds, ensure_ascii=False)}\n")
