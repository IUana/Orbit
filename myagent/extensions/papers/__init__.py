"""论文扩展（D13 / D63 / D74 / D94）：早报里的论文一段、反馈按钮、读全文写笔记、论文页、顶会论文池、标注页。

venue_pool.py 是顶会论文池，venues.py 是各会议官网，rank.py 排序，sections.py 写早报那一段；
fulltext.py 找到全文，paper_text.py 解析成段落，deep_read.py 精读和核对，ask.py 读完接着问，library.py 排队、存取、给论文页；
labeling.py 是标注页和排序评测，config.py 读 sources.toml。外部原文都只进隔离分读器（不变量 7）。
"""
import json
import logging
import re

from ...personal.daily.quarantine import ingest
from ...personal.ext import Action, ToolError, empty, params, sub
from ...personal.rules import allowed
from ...personal.settings import atomic_write
from . import labeling
from .ask import Asks, make_tool
from .config import load_sources_config
from .library import DAILY, HOW_TO, Library
from .rank import rank_papers_async
from .search import fetch_arxiv, make_arxiv_tool
from .sections import paper_section
from .venue_pool import INIT_KEY, VenuePool

log = logging.getLogger("myagent.papers")
FEEDBACK_USAGE = "用法：/feedback <item_id> <not_interested|to_read|deep_read>"


def register(orbit):
    p = Papers(orbit)
    if orbit.online:
        orbit.tool(make_arxiv_tool())
    orbit.action(Action("brief_feedback", "记录用户对早报里论文的反馈（item_id 见早报）：not_interested / to_read / deep_read。", p.brief_feedback, params(["item_id", "action"], item_id="integer", action="string"),
                        "/feedback", parse_feedback, auto=True))
    orbit.action(Action("papers_status", "查看顶会论文池（D63）：池子大小、已收录的会议届次、今天推了哪几篇。"
                        "用户问“论文池建好了吗”“收了哪些会议”时用它。", p.status, params([]), "/papers", empty, read_only=True))
    orbit.action(Action("papers_refresh", "立即在后台刷新顶会论文池（只读访问各会议官网，耗时较长）。用户明确要求刷新时才用。",
                        p.papers_refresh, params([]), "/papers", sub("refresh", "刷新")))
    orbit.action(Action("paper_read", "读一篇论文的全文，写成笔记放在桌面端的“论文”页。用户给了 arXiv 链接、编号、论文的英文标题或本机 PDF 的路径，"
                        "要你读、精读、深读时用；早报里的论文改用 brief_feedback 的 deep_read。在后台读，读好了会另外告诉用户。",
                        p.paper_read, params(["paper"], paper="string"), "/深读", lambda arg: {"paper": arg}, auto=True, tool_guard=p.guard_path))
    orbit.tool(make_tool(p.asks), space="study")
    orbit.card("brief_feedback", p.on_button,
               toasts={"not_interested": "已标记不感兴趣", "to_read": "已加入待读", "deep_read": "开始读全文…",
                       "useful": "已记录：有用", "useless": "已记录：无用"})
    orbit.on("morning", p.papers, order=30)
    orbit.on("evening", p.feedback_today, order=20)
    orbit.on("plan", p.reading, order=60)
    orbit.on("home", p.home)
    orbit.on("startup", p.first_build)
    orbit.on("startup", p.lib.start_due)
    orbit.job("paper-daily", p.lib.start_due, kind="daily", at="05:30", quiet=True)      # 每天备好一篇（D94 ⑦），默认关
    orbit.job("venue-refresh", p.refresh, kind="weekly", at="04:10", days=[0])     # 每周查一次官网有没有新一届（只读，不高频轮询）
    orbit.setup_question("paper_keywords", "论文关键词", "大模型安全, agent 记忆（逗号分隔）", p.first_keywords)
    orbit.request(("papers_page",), lambda msg: p.lib.overview())
    orbit.request(("papers_note",), lambda msg: p.note(str(msg.get("key"))))
    orbit.request(("papers_figure",), lambda msg: {"src": p.lib.figure(str(msg.get("key")), str(msg.get("name")))})
    orbit.request(("papers_share",), lambda msg: {"taken": p.lib.share(str(msg.get("key")), str(msg.get("want") or ""))})
    orbit.request(("papers_add", "papers_ask", "papers_drop", "papers_daily"), p.page_act)
    orbit.request(("labels_overview", "labels_set", "labels_undo", "labels_batch"), p.labels)


def parse_feedback(arg: str) -> dict:
    w = arg.split()
    if len(w) != 2 or not w[0].isdigit():
        raise ToolError(FEEDBACK_USAGE)
    return {"item_id": int(w[0]), "action": w[1]}


class Papers:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock = orbit, orbit.store, orbit.clock
        self.lib = Library(orbit)
        self.asks = Asks(orbit, self.lib)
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

    async def _arxiv(self, src: dict) -> list[dict]:
        if "raw_items" in self.orbit.opts:      # 测试注入
            return [r for r in self.orbit.opts["raw_items"] or [] if r["source"] == "arxiv"]
        if src["arxiv_enabled"] and self.orbit.online:
            try:
                return await fetch_arxiv(src["keywords"], max_results=src["arxiv_max_results"])
            except Exception as e:
                log.warning("arxiv fetch failed: %r", e)
        return []

    async def papers(self):
        """顶会论文池每天选几篇；池子还没建好或没开时才用 arXiv（只有 sources.toml 里显式开启才有）。"""
        src = self._config()
        fallback = await self._ingest(await self._arxiv(src))
        papers = await self._from_pool(src) if src["venues_enabled"] else []
        if not papers and fallback:
            papers = await rank_papers_async(allowed(self.store, "brief", fallback), store=self.store, embedder=self.orbit.memory.embedder,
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

    # ---------------- 反馈、精读 ----------------
    def feedback(self, item_id: int, action: str) -> str:
        """记下反馈，返回给用户的一句话。点深读就在后台读全文。"""
        self.store.record_feedback(item_id, action)
        self.lib.sync()
        if action != "deep_read" or not self.lib.can_read():
            return "已记录反馈。"
        row = next(iter(self.lib.rows("item_id = ? OR norm = (SELECT norm FROM paper_reads WHERE item_id = ?)", item_id, item_id)), None)
        return self._reading(self.lib.ask(row["key"], "chat")) if row else "已记录反馈。"

    def on_button(self, v: dict) -> dict:
        return {"item_id": int(v["item_id"]), "action": str(v["action"]), "text": self.feedback(int(v["item_id"]), str(v["action"]))}

    def brief_feedback(self, item_id: int, action: str) -> str:
        try:
            return self.feedback(int(item_id), action)
        except ValueError as e:
            raise ToolError(str(e))

    def paper_read(self, paper: str) -> str:
        return self._reading(self.lib.add(paper, "chat"))

    @staticmethod
    def _reading(row: dict) -> str:
        """不带标题：标题是外面来的文字，这句话会进对话。"""
        if row["state"] == "ready":
            return f"这篇已经读过了，笔记在桌面端的“论文”页。用户想聊内容就用 paper_ask，编号 {row['no']}。"
        return "在后台读全文了，读好了告诉你；笔记会放在桌面端的“论文”页。" + ("这个 PDF 的正文会发给你配的阅读模型。" if row["path"] else "")

    def note(self, key: str) -> dict:
        return {**self.lib.note(key), "asks": self.asks.listed(key)}

    def guard_path(self, paper: str):
        """本机文件只能是用户自己说的那个：正文要发给模型，不能由模型去挑。"""
        if re.search(r"[\\/]|\.pdf\s*$", paper) and "://" not in paper and paper.strip().strip("\"'") not in self.orbit.last_said():
            raise ToolError("PDF 的路径要用户自己说出来。" + HOW_TO)

    def page_act(self, msg: dict) -> dict:
        """论文页上的按钮：加一篇、现在就读、不读了、每天备好一篇的开关。"""
        kind = msg["type"]
        if kind == "papers_add":
            self.lib.add(str(msg.get("text") or ""), "page")
        elif kind == "papers_ask":
            self.lib.ask(str(msg.get("key")), "page")
        elif kind == "papers_drop":
            self.lib.drop(str(msg.get("key")))
        else:
            self.orbit.save_setting(DAILY, "on" if msg.get("on") else "off")
        return {"type": "papers_page", **self.lib.overview()}

    def feedback_today(self) -> str | None:
        day_start = self.clock.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        rows = self.store.db.execute("SELECT action, COUNT(*) AS n FROM feedback WHERE ts >= ? GROUP BY action ORDER BY action",
                                     (day_start,)).fetchall()
        return "**📊 今日情报反馈**\n" + "、".join(f"{r['action']}×{r['n']}" for r in rows) if rows else None

    def reading(self) -> list[dict]:
        """今日计划里的论文：读好了没看的在前，没有才提待读的。"""
        self.lib.sync()
        ready = self.lib.rows("state = 'ready' AND opened_at IS NULL ORDER BY read_at DESC LIMIT 1")
        return [{"kind": "reading_queue", "title": f"看读好的论文：{(r['short'] or r['title'])[:80]}", "detail": "笔记在桌面端的“论文”页，约 10 分钟",
                 "ref_id": r["key"]} for r in ready] or [
            {"kind": "reading_queue", "title": f"精读论文：{r['title'][:80]}", "detail": r["url"] or "来自待读队列", "ref_id": r["key"]}
            for r in self.lib.rows("state = 'queued' ORDER BY added_at DESC LIMIT 3")]

    def home(self) -> list[dict]:
        self.lib.sync()
        ready, queued = len(self.lib.rows("state = 'ready' AND opened_at IS NULL")), len(self.lib.rows("state = 'queued'"))
        text = f"读好了 {ready} 篇论文没看" if ready else f"待读论文 {queued} 篇" if queued else ""
        return [{"space": "study", "icon": "tag", "text": text, "page": "papers"}] if text else []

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
