"""顶会论文池（D63）：官网列表 → 关键词门槛 → 补摘要 → 入池；每天按“新批次优先、平时挖存量”选 3 篇。

和 arXiv 流程的区别：
- 池子在 venue_papers 表里，标题 / 摘要只给代码用（关键词门槛、词面和向量排序），不进任何模型。
  只有当天被选中的几篇才进 items、过隔离分读器（不变量 7），所以每天只多 3 次分读调用。
- “新”的定义：池子初始化之后才发现的、本年度及以后的论文，发现后 30 天内。初始化那一次全部算存量，
  不然第一个月每篇都是“新”。
- 选篇由代码决定：新论文最多占 2 个位置，剩下的给存量；大约每 3 天有一天，存量位换成从候选里随机抽一篇（探索位），
  给评测攒不受排序影响的反馈（R6 的结论）。
- 历史反馈只用正反馈：arXiv 时期的“不感兴趣”多半是论文质量问题，不代表话题不感兴趣（用户 12-10 决定）。
"""
import asyncio
import inspect
import json
import logging
import random
import urllib.request

from ...personal.daily.arxiv import match_keywords
from ...personal.rules import allowed
from .search import lookup_abstract
from .venues import MIN_PAPERS, editions_for, norm_title, parse, parse_ndss_abstract

log = logging.getLogger("myagent.personal.venues")

POOL_SINCE = 2024
NEW_DAYS = 30
INIT_KEY = "venue_pool_initialized_at"
NEGATIVE = {"not_interested", "useless"}
UA = "MyAgent-PA/1.0 (personal paper digest; read-only)"


def _http_get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")


class VenuePool:
    """http(url) -> str 和 arxiv(title) -> (摘要, 链接) | None 都可以注入，测试不联网。"""

    def __init__(self, store, clock, *, http=None, arxiv=None, sleep=asyncio.sleep, delay: float = 3.0):
        self.store, self.clock = store, clock
        self.http = http or (lambda url: asyncio.to_thread(_http_get, url))
        self.arxiv = arxiv or lookup_abstract
        self.sleep, self.delay = sleep, delay

    async def _get(self, url: str) -> str:
        res = self.http(url)
        return await res if inspect.isawaitable(res) else res

    # ---------------- 刷新 ----------------
    async def refresh(self, keywords: list[str]) -> dict:
        """检查每届会议的官网。往年已经成功取过的不再取；今年和明年的每次都重取，
        因为录用列表按轮次（cycle）陆续增加。返回每届的结果，方便 /papers 展示。"""
        now = self.clock.now()
        db = self.store.db
        done = {r["id"]: r["status"] for r in db.execute("SELECT id, status FROM venue_editions")}
        report = []
        for year in range(POOL_SINCE, now.year + 2):
            for group in editions_for(year):
                eid = group[0].id
                if done.get(eid) == "ok" and year < now.year:
                    continue
                report.append(await self._refresh_edition(group, keywords))
        if self.store.kv_get(INIT_KEY) is None:
            self.store.kv_set(INIT_KEY, self.clock.time())
        return {"editions": report, "pool": self.size()}

    async def _refresh_edition(self, group, keywords) -> dict:
        eid, status, papers, used = group[0].id, "empty", [], group[0]
        for ed in group:                       # CCS 等会议有多种候选格式，第一个解析出论文的算数
            try:
                papers = parse(ed, await self._get(ed.url))
            except Exception as e:
                status = f"error: {type(e).__name__}: {str(e)[:80]}"
                continue
            if len(papers) >= MIN_PAPERS:
                status, used = "ok", ed
                break
            status, papers = "empty", []
        matched = []
        for p in papers:
            # 列表里有摘要就按标题 + 摘要筛；只有标题的会议先按标题筛，过了门槛再去补摘要
            if match_keywords(f"{p['title']}\n{p['abstract']}", keywords):
                matched.append(p)
        added = 0
        for p in matched:
            added += await self._add(used, p)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO venue_editions(id, venue, year, url, parser, fetched_at, n_listed, n_matched, status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET url = excluded.url,"
                " parser = excluded.parser, fetched_at = excluded.fetched_at, n_listed = excluded.n_listed,"
                " n_matched = excluded.n_matched, status = excluded.status",
                (eid, used.venue, used.year, used.url, used.parser, self.clock.time(), len(papers), len(matched), status))
        if status != "ok":
            log.info("venue edition %s: %s", eid, status)
        return {"id": eid, "status": status, "listed": len(papers), "matched": len(matched), "added": added}

    async def _add(self, ed, p) -> int:
        nt = norm_title(p["title"])
        key = f"{ed.venue}:{ed.year}:{nt[:80]}"
        if not nt:
            return 0
        old = self.store.db.execute("SELECT abstract FROM venue_papers WHERE key = ?", (key,)).fetchone()
        if old is not None:
            if not old["abstract"] and p["abstract"]:     # 官网后来补上了摘要（2026 届就是先空着）
                with self.store.db:
                    self.store.db.execute("UPDATE venue_papers SET abstract = ? WHERE key = ?", (p["abstract"], key))
            return 0
        abstract, url = p["abstract"], p["url"]
        if not abstract:
            abstract, found_url = await self._find_abstract(ed, p)
            url = url or found_url
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO venue_papers(key, venue, year, track, title, norm_title, url, abstract, authors, first_seen)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key, ed.venue, ed.year, ed.track, p["title"], nt, url or ed.url, abstract, p["authors"],
                 self.clock.time()))
        return 1

    async def _find_abstract(self, ed, p) -> tuple[str, str]:
        """NDSS 去单篇页面取；其余只有标题的会议去 arXiv 按标题找预印本。失败只是没有摘要，不影响入池。"""
        try:
            if ed.parser == "ndss" and p["url"]:
                return parse_ndss_abstract(await self._get(p["url"])), ""
            await self.sleep(self.delay)       # arXiv API 要求请求之间至少隔 3 秒
            found = await self.arxiv(p["title"])
            return found if found else ("", "")
        except Exception as e:
            log.info("abstract lookup failed for %r: %r", p["title"][:60], e)
            return "", ""

    # ---------------- 查询 ----------------
    def size(self) -> int:
        return self.store.db.execute("SELECT COUNT(*) FROM venue_papers").fetchone()[0]

    def status(self) -> dict:
        db = self.store.db
        today = self.clock.now().strftime("%Y-%m-%d")
        eds = [dict(r) for r in db.execute("SELECT * FROM venue_editions ORDER BY year DESC, venue")]
        unpushed = db.execute("SELECT COUNT(*) FROM venue_papers WHERE pushed_day IS NULL").fetchone()[0]
        return {"initialized": self.store.kv_get(INIT_KEY) is not None, "pool": self.size(), "unpushed": unpushed,
                "new": sum(1 for r in self._candidates() if self._is_new(r)), "editions": eds,
                "today": [dict(r) for r in db.execute("SELECT venue, year, title, slot FROM venue_papers"
                                                       " WHERE pushed_day = ? ORDER BY push_rank", (today,))]}

    def _is_new(self, row) -> bool:
        init = self.store.kv_get(INIT_KEY)
        now = self.clock.time()
        return (init is not None and row["first_seen"] > init and now - row["first_seen"] <= NEW_DAYS * 86400
                and row["year"] >= self.clock.now().year)

    def _candidates(self) -> list[dict]:
        """没推过、也没以 arXiv 预印本的形式推过的论文（按规范化标题比对）。"""
        pushed = set()
        for r in self.store.db.execute("SELECT items_json FROM briefs WHERE kind = 'morning'"):
            try:
                data = json.loads(r["items_json"] or "{}")
            except ValueError:
                continue
            rows = data.get("items", []) if isinstance(data, dict) else data
            pushed.update(norm_title(x.get("title") or "") for x in rows if isinstance(x, dict))
        rows = [dict(r) for r in self.store.db.execute("SELECT * FROM venue_papers WHERE pushed_day IS NULL")
                if r["norm_title"] not in pushed]
        return allowed(self.store, "brief", rows)       # 用户说过早报里不想看到的（D89）

    # ---------------- 每天选篇 ----------------
    async def select_today(self, *, keywords, embedder=None, per_day: int = 3, new_slots: int = 2,
                           explore_every: int = 3, mode: str = "hybrid") -> list[dict]:
        """返回今天要推的论文（已排好序，带 slot 和分数）。同一天重复调用返回同一批。"""
        from .rank import rank_papers_async
        today_dt = self.clock.now()
        today = today_dt.strftime("%Y-%m-%d")
        db = self.store.db
        chosen = [dict(r) for r in db.execute("SELECT * FROM venue_papers WHERE pushed_day = ? ORDER BY push_rank",
                                              (today,))]
        if chosen:
            return [self._as_item(r, {}) for r in chosen]
        cands = self._candidates()
        if not cands:
            return []
        feedback = [f for f in self.store.list_feedback(limit=200)
                    if not (f.get("source") == "arxiv" and f.get("action") in NEGATIVE)]

        async def rank(rows):
            if not rows:
                return []
            items = [{"id": None, "key": r["key"], "title": r["title"], "body": r["abstract"] or "",
                      "quarantined_json": {}, "extra": {}, "published": r["first_seen"]} for r in rows]
            return await rank_papers_async(items, store=self.store, embedder=embedder, feedback_rows=feedback,
                                           security_keywords=keywords, mode=mode)

        new = [r for r in cands if self._is_new(r)]
        new_ranked = await rank(new)
        picks = [(x, "new") for x in new_ranked[:new_slots]]
        taken = {x["key"] for x, _ in picks}
        backlog = [r for r in cands if r["key"] not in taken and not self._is_new(r)]
        back_ranked = await rank(backlog)
        rest = per_day - len(picks)
        back_picks = [(x, "backlog") for x in back_ranked[:rest]]
        explore = explore_every > 0 and today_dt.toordinal() % explore_every == 0
        if explore and back_picks:
            # 探索位：从剩下的存量候选里按日期做种子随机抽，同一天结果固定、可复现
            pool = [x for x in back_ranked if x["key"] not in {b["key"] for b, _ in back_picks[:-1]}]
            back_picks[-1] = (random.Random(today).choice(pool), "explore")
        picks += back_picks
        by_key = {r["key"]: r for r in cands}
        out = []
        with self.store.db:
            for rank_no, (x, slot) in enumerate(picks):
                db.execute("UPDATE venue_papers SET pushed_day = ?, slot = ?, push_rank = ? WHERE key = ?",
                           (today, slot, rank_no, x["key"]))
                row = {**by_key[x["key"]], "slot": slot}
                out.append(self._as_item(row, x))
        return out

    def mark_item(self, key: str, item_id: int) -> None:
        with self.store.db:
            self.store.db.execute("UPDATE venue_papers SET item_id = ? WHERE key = ?", (int(item_id), key))

    @staticmethod
    def _as_item(row: dict, scores: dict) -> dict:
        """变成 ingest_daily_sources 认的 raw item；extra 里带会议、年份和位置标签，卡片要用。"""
        return {
            "source": "venue", "ext_id": row["key"], "url": row["url"] or "", "title": row["title"],
            "published": row["first_seen"], "body": row["abstract"] or row["title"],
            "extra": {"venue": row["venue"], "year": row["year"], "track": row["track"], "slot": row.get("slot")},
            "scores": {k: scores.get(k, 0.0) for k in
                       ("keyword_score", "lexical_score", "pref_score", "vector_score", "total_score")},
        }
