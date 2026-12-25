"""论文和资讯扩展（D13 / D63 / D74）：早报里的论文和动态两段、反馈按钮、深读笔记、待读队列、顶会论文池、标注页。

venue_pool.py 是顶会论文池，venues.py / builders.py / rss.py 是各个来源，rank.py 排序，sections.py 写早报那两段，
labeling.py 是标注页和排序评测，config.py 读 sources.toml。外部原文都从 daily/quarantine.ingest 过隔离分读器（不变量 7）。
"""
import json
import logging
import re

from ...personal.daily.quarantine import ingest
from ...personal.ext import Action, ToolError, empty, params, sub
from ...personal.settings import atomic_write
from . import labeling
from .builders import fetch_builders
from .config import load_sources_config
from .deep_read import quarantine_deep_read
from .rank import rank_news, rank_papers_async
from .rss import fetch_rss_feeds
from .search import fetch_arxiv, make_arxiv_tool
from .sections import news_section, paper_section
from .venue_pool import INIT_KEY, VenuePool

log = logging.getLogger("myagent.papers")
NEWS = ("x", "podcast", "blog", "rss")
FEEDBACK_USAGE = "用法：/feedback <item_id> <not_interested|to_read|deep_read|useful|useless>"


def register(orbit):
    p = Papers(orbit)
    if orbit.online:
        orbit.tool(make_arxiv_tool())
    orbit.action(Action("brief_feedback", "记录用户对早报条目的反馈（item_id 见早报）：not_interested / to_read / deep_read / "
                        "useful / useless。", p.brief_feedback, params(["item_id", "action"], item_id="integer", action="string"),
                        "/feedback", parse_feedback, auto=True))
    orbit.action(Action("papers_status", "查看顶会论文池（D63）：池子大小、已收录的会议届次、今天推了哪几篇。"
                        "用户问“论文池建好了吗”“收了哪些会议”时用它。", p.status, params([]), "/papers", empty, read_only=True))
    orbit.action(Action("papers_refresh", "立即在后台刷新顶会论文池（只读访问各会议官网，耗时较长）。用户明确要求刷新时才用。",
                        p.papers_refresh, params([]), "/papers", sub("refresh", "刷新")))
    orbit.card("brief_feedback", lambda v: {**p.feedback(int(v["item_id"]), str(v["action"])), "text": "已记录反馈。"},
               toasts={"not_interested": "已标记不感兴趣", "to_read": "已加入待读", "deep_read": "后台深读中…",
                       "useful": "已记录：有用", "useless": "已记录：无用"})
    orbit.on("morning", p.papers, order=30)
    orbit.on("morning", p.news, order=50)
    orbit.on("evening", p.feedback_today, order=20)
    orbit.on("plan", p.reading, order=60)
    orbit.on("home", p.home)
    orbit.on("startup", p.first_build)
    orbit.job("venue-refresh", p.refresh, kind="weekly", at="04:10", days=[0])     # 每周查一次官网有没有新一届（只读，不高频轮询）
    orbit.setup_question("paper_keywords", "论文关键词", "大模型安全, agent 记忆（逗号分隔）", p.first_keywords)
    orbit.request(("labels_overview", "labels_set", "labels_undo", "labels_batch"), p.labels)


def parse_feedback(arg: str) -> dict:
    w = arg.split()
    if len(w) != 2 or not w[0].isdigit():
        raise ToolError(FEEDBACK_USAGE)
    return {"item_id": int(w[0]), "action": w[1]}


class Papers:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock = orbit, orbit.store, orbit.clock
        self.refreshing = None          # 正在跑的刷新任务，同时只开一个

    def first_keywords(self, text: str):
        """首启向导里填的关键词。只在还没有 sources.toml 时写：已有的配置归设置页编辑，向导不覆盖。"""
        words = [w.strip() for w in re.split("[,，]", text) if w.strip()]
        path = self.orbit.home / "sources.toml"
        if words and not path.is_file():
            atomic_write(path, f"[arxiv]\nkeywords = {json.dumps(words, ensure_ascii=False)}\n")

    # ---------------- 早报 ----------------
    def _config(self) -> dict:
        return load_sources_config(self.orbit.home)

    async def _ingest(self, raw: list[dict]) -> list[dict]:
        return await ingest(self.store, self.orbit.quarantine_llm, self.clock, raw)

    async def _fetch(self, sources: tuple, *fetchers) -> list[dict]:
        """fetchers：[(开没开, 名字, 取数函数)]。一个来源取不到只记日志。"""
        if "raw_items" in self.orbit.opts:      # 测试注入
            return [r for r in self.orbit.opts["raw_items"] or [] if r["source"] in sources]
        out = []
        for on, name, fetch in fetchers:
            if on and self.orbit.online:
                try:
                    out += await fetch()
                except Exception as e:
                    log.warning("%s fetch failed: %r", name, e)
        return out

    async def papers(self):
        """顶会论文池每天选几篇；池子还没建好或没开时才用 arXiv（只有 sources.toml 里显式开启才有）。"""
        src = self._config()
        raw = await self._fetch(("arxiv",), (src["arxiv_enabled"], "arxiv", lambda: fetch_arxiv(
            src["keywords"], max_results=src["arxiv_max_results"])))
        fallback = await self._ingest(raw)
        papers = await self._from_pool(src) if src["venues_enabled"] else []
        if not papers and fallback:
            papers = await rank_papers_async(fallback, store=self.store, embedder=self.orbit.memory.embedder,
                                             security_keywords=src["keywords"])
        return await paper_section(self.store, self.orbit.llm, papers, venue_mode=src["venues_enabled"] and not fallback)

    async def _from_pool(self, src: dict) -> list[dict]:
        """D63：从顶会论文池选今天的几篇，只让这几篇进 items、过隔离分读器。出错只记日志，早报照常出。"""
        try:
            pool = VenuePool(self.store, self.clock)
            picks = await pool.select_today(
                keywords=src["keywords"], embedder=self.orbit.memory.embedder, per_day=src["venues_per_day"],
                new_slots=src["venues_new_slots"], explore_every=src["venues_explore_every"], mode=src["venues_rank_mode"])
            ingested = await self._ingest(picks)
        except Exception as e:
            log.warning("venue paper selection failed: %r", e)
            return []
        out = []
        for raw, it in zip(picks, ingested):
            pool.mark_item(raw["ext_id"], it["id"])
            out.append({**it, **raw["scores"], "extra": raw["extra"]})
        return out

    async def news(self):
        src = self._config()
        raw = await self._fetch(NEWS, (src["builders_enabled"], "builders", fetch_builders),
                                (src["rss_feeds"], "rss", lambda: fetch_rss_feeds(src["rss_feeds"])))
        # 只取最新 20 条进隔离分读器，避免串行调用太多
        raw = sorted(raw, key=lambda x: float(x.get("published") or 0.0), reverse=True)[:20]
        return await news_section(self.orbit.llm, rank_news(await self._ingest(raw), store=self.store))

    # ---------------- 反馈、深读、待读 ----------------
    def feedback(self, item_id: int, action: str) -> dict:
        res = self.store.record_feedback(item_id, action)
        item = self.store.get_item(item_id) if action == "deep_read" else None
        if item:
            self.orbit.spawn(self._deep_read(item), f"deep_read:{item_id}")
        return res

    def brief_feedback(self, item_id: int, action: str) -> str:
        try:
            return f"已记录反馈：{self.feedback(int(item_id), action)}"
        except ValueError as e:
            raise ToolError(str(e))

    async def _deep_read(self, item: dict):
        q = item.get("quarantined_json") or {}
        body = q.get("summary") if isinstance(q, dict) else ""
        try:
            await quarantine_deep_read(
                self.orbit.quarantine_llm, arxiv_id=item.get("ext_id") or str(item["id"]), title=item.get("title") or "",
                abstract_or_body=body or item.get("title") or "", url=item.get("url") or "", vault_root=self.orbit.cfg.vault,
                store=self.store, item_id=item["id"], read_on=self.clock.now().strftime("%Y-%m-%d"))
        except Exception:
            log.exception("deep_read failed for item %s", item.get("id"))

    def feedback_today(self) -> str | None:
        day_start = self.clock.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        rows = self.store.db.execute("SELECT action, COUNT(*) AS n FROM feedback WHERE ts >= ? GROUP BY action ORDER BY action",
                                     (day_start,)).fetchall()
        return "**📊 今日情报反馈**\n" + "、".join(f"{r['action']}×{r['n']}" for r in rows) if rows else None

    def reading(self) -> list[dict]:
        return [{"kind": "reading_queue", "title": f"精读论文：{r['title'][:80]}", "detail": r.get("url") or "来自待读队列",
                 "ref_id": str(r["item_id"])} for r in self.store.list_reading_queue(status="queued", limit=3)]

    def home(self) -> list[dict]:
        n = len(self.store.list_reading_queue("queued", 200))
        return [{"space": "study", "icon": "tag", "text": f"待读论文 {n} 篇", "page": "chat", "draft": "/papers"}] if n else []

    # ---------------- 顶会论文池 ----------------
    def _pool(self) -> VenuePool | None:
        """能联网刷新的论文池；测试从 opts 注入，不联网的进程没有。"""
        if "pool" in self.orbit.opts:
            return self.orbit.opts["pool"](self.store, self.clock)
        return VenuePool(self.store, self.clock) if self.orbit.online else None

    def start_refresh(self) -> bool:
        """后台刷新；已经在刷就不重复开。返回这次有没有新开。"""
        if self.refreshing is not None and not self.refreshing.done():
            return False
        self.refreshing = self.orbit.spawn(self.refresh(), "venue-refresh")
        return True

    def first_build(self):
        if self._pool() is not None and self.store.kv_get(INIT_KEY) is None:
            self.start_refresh()      # 第一次建池要几分钟到半小时，放后台，不挡开机补发

    async def refresh(self) -> dict | None:
        src, pool = self._config(), self._pool()
        if pool is None or not src["venues_enabled"]:
            return None
        try:
            with self.orbit.tracer.span("venues", "refresh"):
                res = await pool.refresh(src["keywords"])
        except Exception:
            log.exception("venue pool refresh failed")
            return None
        log.info("venue pool refresh: %d editions ok, %d papers added, pool %d",
                 sum(1 for e in res["editions"] if e["status"] == "ok"), sum(e["added"] for e in res["editions"]), res["pool"])
        return res

    def papers_refresh(self) -> str:
        if self._pool() is None:
            raise ToolError("这个进程没有接顶会论文池（只有常驻网关会自动刷新）。")
        if not self.start_refresh():
            return "论文池已经在刷新了，完成后用 /papers 看结果。"
        return "已在后台刷新顶会论文池（只读访问各会议官网，第一次要几分钟到半小时），完成后用 /papers 看结果。"

    def status(self) -> str:
        st = VenuePool(self.store, self.clock).status()
        running = self.refreshing is not None and not self.refreshing.done()
        lines = [f"顶会论文池：{st['pool']} 篇（未推送 {st['unpushed']}，其中新批次 {st['new']}）"
                 + ("，正在刷新" if running else "") + ("" if st["initialized"] else "，还没建立过")]
        if st["today"]:
            lines.append("今天推送：" + "；".join(f"[{r['venue']} {r['year']}{' · 新' if r['slot'] == 'new' else ''}"
                                               f"{' · 探索' if r['slot'] == 'explore' else ''}] {r['title']}" for r in st["today"]))
        ok = [e for e in st["editions"] if e["status"] == "ok"]
        bad = [e for e in st["editions"] if e["status"] != "ok"]
        if ok:
            lines.append("已收录：" + "、".join(f"{e['venue']} {e['year']}（{e['n_matched']}/{e['n_listed']}）" for e in ok[:30]))
        if bad:
            lines.append("还没取到：" + "、".join(f"{e['venue']} {e['year']}" for e in bad[:30]))
        return "\n".join(lines)

    # ---------------- 标注页（D74 A3）：标注只进评测，不进画像 ----------------
    async def labels(self, msg: dict) -> dict:
        kind = msg["type"]
        if kind == "labels_set":
            labeling.label(self.store, self.clock, str(msg.get("key") or ""), str(msg.get("interest") or ""),
                           goal_id=msg.get("goal_id") or None, goal_label=msg.get("goal_label") or None)
        elif kind == "labels_undo":
            labeling.undo_last(self.store)
        elif kind == "labels_batch":
            await labeling.make_batch(self.store, self.clock, keywords=self._config()["keywords"], embedder=self.orbit.memory.embedder)
        return {"type": "labels_overview", **labeling.overview(self.store)}
