"""动态的存取：写好的每一条、用户点过什么、由此得出的口味。表归这个扩展自己建，不进底座的库结构。

存下来的标题和正文是分读、改写之后的，不存外部原文；用户的操作另记一份（feed_events），试用期算指标用。
"""
import json
from collections import Counter

import numpy as np

from . import focus
from .pick import Candidate, Taste, same_event
from .sources import canonical

SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_posts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, ext_id TEXT NOT NULL, space TEXT NOT NULL DEFAULT 'study',
  kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, topic TEXT NOT NULL DEFAULT '', author TEXT NOT NULL,
  url TEXT NOT NULL, via TEXT NOT NULL DEFAULT '', more TEXT NOT NULL DEFAULT '[]', why TEXT NOT NULL, score REAL, injection INTEGER NOT NULL DEFAULT 0,
  published REAL, created_at REAL NOT NULL, vec BLOB,
  seen_at REAL, liked_at REAL, less TEXT, deleted_at REAL,
  UNIQUE(source, ext_id)
);
CREATE TABLE IF NOT EXISTS feed_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL DEFAULT ''
);
"""
DAY = 86400
KEEP_DAYS = 30            # 点了喜欢的一直留着，别的到期清掉（AI HOT 的条款也不许存成历史库）
SHOWN = 80
MAX_MORE = 3              # 一条动态最多列几个其他来源
LESS_KV = "feed_less"     # {"topics": [...], "authors": [...]}：点过“少看”的，页面上看得到、能撤


def _openable(url: str) -> bool:
    return url.startswith("https://")            # 页面上只有 https 的来源能点，别的列出来也没用


class Posts:
    def __init__(self, store, clock):
        self.store, self.db, self.clock = store, store.db, clock
        self.db.executescript(SCHEMA)

    # ---------------- 写 ----------------
    def known(self, source: str, ext_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM feed_posts WHERE source = ? AND ext_id = ?", (source, ext_id)).fetchone() is not None

    def merge(self, c: Candidate) -> bool:
        """这件事一周内写过了：只把来源补到那一条上，不再出新的。删掉的、点过少看的也算写过。"""
        url = canonical(c.item.url)
        for r in self.db.execute("SELECT id, url, vec, more FROM feed_posts WHERE created_at > ? ORDER BY id DESC", (self.clock.time() - 7 * DAY,)):
            vec = np.frombuffer(r["vec"], dtype=np.float32) if r["vec"] else None
            if same_event(c, canonical(r["url"]), vec):
                more = json.loads(r["more"])
                if _openable(c.item.url) and url not in {canonical(x["url"]) for x in [{"url": r["url"]}, *more]} and len(more) < MAX_MORE:
                    more.append({"author": c.item.author, "url": c.item.url})
                    with self.db:
                        self.db.execute("UPDATE feed_posts SET more = ? WHERE id = ?", (json.dumps(more, ensure_ascii=False), r["id"]))
                return True
        return False

    def add(self, c: Candidate, text: dict, created: float) -> int:
        it, more, urls = c.item, [], {canonical(c.item.url)}
        for x in c.more:
            if _openable(x.url) and canonical(x.url) not in urls and len(more) < MAX_MORE:
                urls.add(canonical(x.url))
                more.append({"author": x.author, "url": x.url})
        with self.db:
            return self.db.execute(
                "INSERT INTO feed_posts(source, ext_id, kind, title, body, topic, author, url, via, more, why, score, injection, published, created_at, vec)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (it.source, it.ext_id, it.kind, text["title"], text["body"], text["topic"], it.author, it.url, it.via, json.dumps(more, ensure_ascii=False),
                 c.why, c.score, int(text["injection"]), it.published, created, None if c.vec is None else c.vec.astype(np.float32).tobytes())).lastrowid

    def authors(self, within: float) -> set[str]:
        return {r["author"] for r in self.db.execute("SELECT author FROM feed_posts WHERE created_at > ?", (self.clock.time() - within,))}

    def purge(self):
        with self.db:
            self.db.execute("DELETE FROM feed_posts WHERE created_at < ? AND liked_at IS NULL", (self.clock.time() - KEEP_DAYS * DAY,))

    # ---------------- 看 ----------------
    def shown(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM feed_posts WHERE deleted_at IS NULL AND less IS NULL ORDER BY created_at DESC, score DESC, id LIMIT ?", (SHOWN,))
        return [{**{k: r[k] for k in ("id", "space", "kind", "title", "body", "topic", "author", "url", "why", "published")}, "more": json.loads(r["more"]),
                 "created": r["created_at"], "liked": r["liked_at"] is not None, "fresh": r["seen_at"] is None} for r in rows]

    def get(self, post_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM feed_posts WHERE id = ? AND deleted_at IS NULL", (post_id,)).fetchone()
        return r and {**{k: r[k] for k in ("id", "source", "ext_id", "title", "body", "author", "url", "published")}, "more": json.loads(r["more"])}

    def seen(self, ids: list[int]):
        """真的滚到过的才算看过：指标的分母是它，不是写了多少条。"""
        now = self.clock.time()
        with self.db:
            for i in ids:
                if self.db.execute("UPDATE feed_posts SET seen_at = ? WHERE id = ? AND seen_at IS NULL", (now, i)).rowcount:
                    self._event(i, "seen")

    # ---------------- 点 ----------------
    def act(self, post_id: int, act: str, reason: str = "") -> dict:
        r = self.db.execute("SELECT * FROM feed_posts WHERE id = ?", (post_id,)).fetchone()
        if r is None:
            raise ValueError("这条动态已经清掉了")
        now = self.clock.time()
        if act in ("like", "unlike"):
            self._set(post_id, "liked_at", now if act == "like" else None)
        elif act in ("delete", "undelete"):
            self._set(post_id, "deleted_at", now if act == "delete" else None)
        elif act == "less":
            value = {"topic": r["topic"], "author": r["author"], "post": "这条"}.get(reason)
            if not value:
                raise ValueError("少看要说明是话题、来源还是只是这条")
            self._set(post_id, "less", reason)
            if reason != "post":
                self.save_less(lambda d: {**d, f"{reason}s": [*(x for x in d[f"{reason}s"] if x != value), value]})
        elif act == "unless":
            self._set(post_id, "less", None)
            if r["less"] in ("topic", "author"):
                self.drop_less(f"{r['less']}s", r[r["less"]])
        elif act != "open":
            raise ValueError(f"不认识的操作：{act}")
        with self.db:
            self._event(post_id, act, reason)
        return {"less": self.less()}

    def discussed(self, post_id: int):
        """真的读了原文来聊才算，点了“讨论”没发出去的不算。"""
        with self.db:
            self._event(post_id, "discuss")

    def _set(self, post_id: int, col: str, value):
        with self.db:
            self.db.execute(f"UPDATE feed_posts SET {col} = ? WHERE id = ?", (value, post_id))

    def _event(self, post_id: int, kind: str, value: str = ""):
        self.db.execute("INSERT INTO feed_events(post_id, ts, kind, value) VALUES (?, ?, ?, ?)", (post_id, self.clock.time(), kind, value))

    def stats(self, days: int) -> dict:
        """试用指标（D84 ⑩）：这些天看过几条，其中打开原文、喜欢或讨论过几条，少看了几条。撤回的不算。"""
        got: dict[int, set] = {}
        undo = {"unlike": "like", "unless": "less"}
        for r in self.db.execute("SELECT post_id, kind FROM feed_events WHERE ts > ? ORDER BY id", (self.clock.time() - days * DAY,)):
            acts = got.setdefault(r["post_id"], set())
            acts.discard(undo[r["kind"]]) if r["kind"] in undo else acts.add(r["kind"])
        seen = [a for a in got.values() if "seen" in a]
        return {"days": days, "seen": len(seen), "used": sum(bool(a & {"open", "like", "discuss"}) for a in seen), "less": sum("less" in a for a in seen)}

    # ---------------- 口味 ----------------
    def less(self) -> dict:
        return {"topics": [], "authors": [], **self.store.kv_get(LESS_KV, {})}

    def save_less(self, change):
        self.store.kv_set(LESS_KV, change(self.less()))

    def drop_less(self, group: str, value: str):
        if group not in ("topics", "authors"):
            raise ValueError(f"不认识的分组：{group}")
        self.save_less(lambda d: {**d, group: [x for x in d[group] if x != value]})
        with self.db:                            # 因为它收起来的那几条也回到页面上
            self.db.execute(f"UPDATE feed_posts SET less = NULL WHERE less = ? AND {group[:-1]} = ?", (group[:-1], value))

    def taste(self) -> Taste:
        """想看和不想看的见 focus.py；喜欢只看最近 60 天的，口味会变。"""
        less = self.less()
        liked = self.db.execute("SELECT author, topic FROM feed_posts WHERE liked_at > ?", (self.clock.time() - 60 * DAY,)).fetchall()
        return Taste(focus.topics(self.store), focus.avoided(self.store), less["topics"], less["authors"],
                     Counter(r["author"] for r in liked), Counter(r["topic"] for r in liked if r["topic"]))
