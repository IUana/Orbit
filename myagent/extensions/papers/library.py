"""论文库（D94 ①）：要读的论文排队、一篇篇读好、存起来给“论文”页看。

排队的来源有三个：早报上点的“加入待读 / 深读”（底座的 reading_queue，sync 抄过来）、贴的 arXiv 链接或标题、本机的 PDF。
同时只读一篇。读正文、挑哪篇、停不停都由代码定；模型只在 deep_read.read 里被调一次。
正文和图存在 PA_HOME/ext_data/papers/<这篇>/，只留在本机；知识库里只放笔记（vault.safe_write_vault_file，用户改过的不覆盖）。
"""
import asyncio
import base64
import hashlib
import json
import logging
import re
from dataclasses import asdict
from functools import partial
from pathlib import Path

from ...personal import goals
from ...personal.daily.quarantine import scrub_line
from ...personal.ext import ToolError
from ...personal.settings import atomic_write
from ...personal.vault import safe_name, safe_write_vault_file
from . import deep_read
from .fulltext import MAX_BYTES, Fetcher, PaperError, Source, Unreachable, arxiv_id, official_pdf
from .paper_text import Block, Paper, page_png, parse_pdf
from .venues import norm_title

log = logging.getLogger("myagent.papers")
SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_reads(
  key TEXT PRIMARY KEY, item_id INTEGER UNIQUE, norm TEXT NOT NULL, title TEXT NOT NULL, short TEXT NOT NULL DEFAULT '',
  authors TEXT NOT NULL DEFAULT '', venue TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', path TEXT NOT NULL DEFAULT '',
  about TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL CHECK(state IN ('queued', 'ready', 'failed', 'dropped')), error TEXT NOT NULL DEFAULT '',
  asked TEXT NOT NULL DEFAULT '', asked_at REAL, added_at REAL NOT NULL, read_at REAL, opened_at REAL,
  version TEXT NOT NULL DEFAULT '', read_url TEXT NOT NULL DEFAULT '', note_json TEXT, note_path TEXT, no INTEGER
);
"""
# 编号：对话里说“论文 #12”用的，给了就不变
NUMBERED = """
CREATE TRIGGER IF NOT EXISTS paper_no AFTER INSERT ON paper_reads WHEN NEW.no IS NULL
BEGIN UPDATE paper_reads SET no = (SELECT COALESCE(MAX(no), 0) + 1 FROM paper_reads) WHERE key = NEW.key; END
"""
DAILY = "PA_PAPER_DAILY"
DAY_KV = "papers_daily"                 # {day, tried}：今天那篇读好了没有、上次什么时候试的
STOCK = 3                               # 备好没打开的满这么多篇就先不读了
RETRY = 3600                            # 没连上的，隔这么久再试
CANDIDATES = 40
HOW_TO = "贴 arXiv 的链接或编号、论文的英文标题，或者本机 PDF 的完整路径。"


class Library:
    def __init__(self, orbit):
        self.orbit, self.store, self.db, self.clock = orbit, orbit.store, orbit.store.db, orbit.clock
        self.web = Fetcher()
        self.task = None                      # 正在读的那一轮，同时只有一轮
        self.now = ""                         # 正在读哪一篇
        self.db.executescript(SCHEMA)
        if "no" not in {r[1] for r in self.db.execute("PRAGMA table_info(paper_reads)")}:        # 老库：按加进来的先后编
            with self.db:
                self.db.execute("ALTER TABLE paper_reads ADD COLUMN no INTEGER")
                self.db.execute("UPDATE paper_reads SET no = (SELECT COUNT(*) FROM paper_reads p WHERE (p.added_at, p.key) <= (paper_reads.added_at, paper_reads.key))")
        self.db.execute(NUMBERED)

    # ---------------- 排队 ----------------
    def sync(self):
        """把早报上点过的抄进来。标成读完、这里却没有笔记的，是 D94 之前只看摘要写的，放回去重读。"""
        with self.db:
            rows = self.db.execute(
                "SELECT rq.item_id, rq.status, rq.added_at, i.title, i.url, i.source, i.quarantined_json, v.venue, v.year, v.authors"
                " FROM reading_queue rq JOIN items i ON i.id = rq.item_id LEFT JOIN venue_papers v ON v.item_id = rq.item_id"
                " LEFT JOIN paper_reads p ON p.item_id = rq.item_id WHERE p.key IS NULL AND rq.status != 'dropped' AND i.title != ''").fetchall()
            for r in rows:
                norm, about = norm_title(r["title"]), json.loads(r["quarantined_json"] or "{}")
                same = self.db.execute("SELECT key, state, item_id, note_path FROM paper_reads WHERE norm = ?", (norm,)).fetchone() if norm else None
                if same:                      # 贴过链接的那篇又在早报上点了，或者同一篇有两个来源：只留一份
                    if same["item_id"] is None:
                        self.db.execute("UPDATE paper_reads SET item_id = ? WHERE key = ?", (r["item_id"], same["key"]))
                        if same["state"] == "ready":
                            self.db.execute("UPDATE reading_queue SET status = 'done', note_path = ? WHERE item_id = ?", (same["note_path"], r["item_id"]))
                    continue
                self.db.execute(
                    "INSERT OR IGNORE INTO paper_reads(key, item_id, norm, title, authors, venue, url, about, state, added_at) VALUES(?,?,?,?,?,?,?,?,'queued',?)",
                    (f"item:{r['item_id']}", r["item_id"], norm, r["title"], (r["authors"] or "")[:300],
                     f"{r['venue']} {r['year']}" if r["venue"] else "arXiv" if r["source"] == "arxiv" else "",
                     r["url"] or "", str(about.get("summary") or "") if isinstance(about, dict) else "", r["added_at"]))
                if r["status"] != "queued":
                    self.db.execute("UPDATE reading_queue SET status = 'queued' WHERE item_id = ?", (r["item_id"],))
            # 之后在早报上改了主意的：点了不感兴趣就拿掉，又点了待读就放回来
            for old, new, status in (("queued", "dropped", "dropped"), ("dropped", "queued", "queued")):
                self.db.execute(f"UPDATE paper_reads SET state = '{new}', asked = '' WHERE state = '{old}'"
                                " AND item_id IN (SELECT item_id FROM reading_queue WHERE status = ?)", (status,))

    def row(self, key: str) -> dict:
        r = self.db.execute("SELECT * FROM paper_reads WHERE key = ?", (str(key),)).fetchone()
        if r is None:
            raise ToolError("没有这篇论文")
        return dict(r)

    def rows(self, where: str, *args) -> list[dict]:
        return [dict(r) for r in self.db.execute(f"SELECT * FROM paper_reads WHERE {where}", args)]

    def _set(self, key: str, **kw):
        with self.db:
            self.db.execute(f"UPDATE paper_reads SET {', '.join(f'{k} = ?' for k in kw)} WHERE key = ?", (*kw.values(), key))

    def _mark_item(self, row: dict, status: str, note_path: str | None = None):
        if row["item_id"] is not None:
            self.store.update_reading_status(row["item_id"], status, note_path=note_path)

    def add(self, text: str, by: str) -> dict:
        """用户给的一篇：链接、编号、标题或 PDF 路径。这里不联网，取不取得到由后台读的时候说。"""
        text = str(text or "").strip().strip("\"'“”‘’《》 ")
        self.sync()
        if id_ := arxiv_id(text):
            key, title, url, path = f"arxiv:{id_}", f"arXiv {id_}", f"https://arxiv.org/abs/{id_}", ""
        elif re.search(r"\.pdf$", text, re.I) and "://" not in text:
            key, title, url, path = *self._local(text), "", text
        elif official_pdf(text):
            key, title, url, path = f"web:{_short_hash(text)}", text.rstrip("/").rsplit("/", 1)[-1], text, ""
        elif "://" in text:
            raise ToolError("这个网站的全文读不了，把论文标题贴过来试试：多半能在 arXiv 上找到。")
        elif len(re.findall(r"[A-Za-z]{2,}", text)) >= 3 and len(text) <= 300:
            key, title, url, path = f"title:{_short_hash(norm_title(text))}", " ".join(text.split()), "", ""
        else:
            raise ToolError(HOW_TO)
        old = next(iter(self.rows("(key = ? OR norm = ? OR (? != '' AND instr(url, ?))) AND norm != '' ORDER BY state = 'ready' DESC, state = 'dropped'",
                                  key, norm_title(title), id_, id_)), None)
        if old is None:
            with self.db:
                self.db.execute("INSERT INTO paper_reads(key, norm, title, venue, url, path, state, added_at) VALUES(?,?,?,?,?,?,'queued',?)",
                                (key, norm_title(title), title, "本地 PDF" if path else "arXiv" if id_ else "", url, path, self.clock.time()))
        elif path and old["state"] != "ready":
            self._set(old["key"], path=path)
        return self.ask(old["key"] if old else key, by)

    def _local(self, path: str) -> tuple[str, str]:
        p = Path(path).expanduser()
        if not p.is_absolute() or not p.is_file():
            raise ToolError(f"没找到这个 PDF：{path}。请给完整路径。")
        if p.stat().st_size > MAX_BYTES:
            raise ToolError("这个 PDF 超过 40 MB，太大了。")
        return f"pdf:{hashlib.sha256(p.read_bytes()).hexdigest()[:16]}", p.stem

    def ask(self, key: str, by: str) -> dict:
        """现在就读这一篇。by：page（在论文页点的，页面自己会更新）或 chat（读好了要说一声）。读过的不重读。"""
        row = self.row(key)
        if row["state"] != "ready":
            if not self.can_read():
                raise ToolError("现在读不了论文：这个进程不联网。")
            self._set(key, state="queued", asked=by, asked_at=self.clock.time(), error="")
            self._mark_item(row, "queued")
            self.start()
        return self.row(key)

    def drop(self, key: str):
        row = self.row(key)
        if row["state"] == "ready":
            raise ToolError("已经读好的不用拿掉")
        self._set(key, state="dropped", asked="")
        self._mark_item(row, "dropped")

    # ---------------- 读 ----------------
    def can_read(self) -> bool:
        return self.orbit.online or "fetcher" in self.orbit.opts

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def daily_on(self) -> bool:
        return self.orbit.setting(DAILY) == "on"

    def start(self, *, daily: bool = False) -> bool:
        if self.running() or not self.can_read():
            return False
        self.web.fetcher = self.orbit.opts.get("fetcher")
        self.task = self.orbit.spawn(self._work(daily), "paper-read")
        return True

    def start_due(self) -> bool:
        """开机、到点和打开论文页时都来问一次：有用户点了还没读的就读；开了每天备一篇、今天还没备好的也读。"""
        self.sync()
        st, day = self.store.kv_get(DAY_KV) or {}, f"{self.clock.now():%Y-%m-%d}"
        due = (self.daily_on() and st.get("day") != day and self.clock.time() - st.get("tried", 0) >= RETRY
               and len(self.rows("state = 'ready' AND opened_at IS NULL")) < STOCK)
        return (due or bool(self._asked())) and self.start(daily=due)

    def _asked(self) -> dict | None:
        return next(iter(self.rows("state = 'queued' AND asked != '' ORDER BY asked_at LIMIT 1")), None)

    async def _work(self, daily: bool):
        while row := self._asked():
            await self._one(row)
        if not daily:
            return
        day = f"{self.clock.now():%Y-%m-%d}"
        self.store.kv_set(DAY_KV, {**(self.store.kv_get(DAY_KV) or {}), "tried": self.clock.time()})
        for row in (await self.order())[:3]:         # 读不了的换下一篇，最多试 3 篇；没连上就等下次
            state = await self._one(row)
            if state == "ready":
                self.store.kv_set(DAY_KV, {"day": day, "tried": self.clock.time()})
            if state != "failed":
                break
        while row := self._asked():                  # 备这一篇的时候用户又点了别的
            await self._one(row)

    async def order(self) -> list[dict]:
        """待读里先读哪篇：和还在跟的科研目标越像越先读；没有目标就读最近加的。"""
        rows = self.rows("state = 'queued' AND asked = '' ORDER BY added_at DESC LIMIT ?", CANDIDATES)
        topics = [" ".join([g["goal"], *(g["constraints"].get("keywords") or [])]) for g in goals.live_goals(self.store, "research")]
        if not topics or len(rows) < 2:
            return rows
        try:
            vecs = await self.orbit.memory.embedder.embed([*topics, *(f"{r['title']}\n{r['about']}" for r in rows)])
        except Exception as e:
            log.warning("paper order falls back to newest: %r", e)
            return rows
        near = (vecs[len(topics):] @ vecs[:len(topics)].T).max(axis=1)
        return [rows[i] for i in sorted(range(len(rows)), key=lambda i: -float(near[i]))]

    async def _one(self, row: dict) -> str:
        """读一篇，返回它现在的状态。没连上、模型没回应的留在待读里，读不了的标成失败。"""
        key, self.now = row["key"], row["key"]
        try:
            with self.orbit.tracer.span("papers", "read", attrs={"key": key}) as sp:
                key = await self._read(row)
                sp.set_attr("dropped", json.loads(self.row(key)["note_json"] or "{}").get("dropped", 0))
            state, error = "ready", ""
            self.share(key)
        except Unreachable as e:
            state, error = "queued", f"{e}，还在待读里，过会儿再试"
        except PaperError as e:
            state, error = "failed", str(e)
        except Exception as e:
            log.exception("reading paper %s failed", key)
            state, error = "queued", f"没读成（{type(e).__name__}），细节在日志里"
        finally:
            self.now = ""
        if state != "ready":
            self._set(key, state=state, error=error, asked="", asked_at=None)
        if row["asked"] == "chat":
            name = scrub_line(self.row(key)["title"], 120)
            await self.orbit.tell(f"论文《{name}》读好了，在桌面端的“论文”页看，约 10 分钟。看完想接着问，说“聊聊论文 #{self.row(key)['no']}”。" if state == "ready"
                                  else f"论文《{name}》没读成：{error}。", "paper", not_memory=True)
        return state

    def share(self, key: str, want: str = "") -> bool:
        """读好了，交给想接着用的扩展（科研扩展拿去对照课题）。want：论文页上是哪个扩展要的，空的是刚读好。返回有没有谁接手。"""
        row, path = self.row(key), self.folder(key) / "text.json"
        if row["state"] != "ready" or not path.is_file():
            return False
        note, paper = json.loads(row["note_json"]), Paper(title=row["title"], blocks=[Block(**b) for b in json.loads(path.read_text(encoding="utf-8"))])
        return bool(self.orbit.ask("paper_read", {
            **{k: row[k] for k in ("key", "no", "title", "short", "note_path")}, "want": want, "url": row["url"] or row["read_url"], "outline": deep_read.outline(note),
            "points": [{k: p[k] for k in ("text", "hit")} for ps in note["sections"].values() for p in ps],
            "paragraphs": [{k: getattr(b, k) for k in ("where", "heading", "text")} for b in paper.readable()], "point": partial(deep_read.point, paper)}))

    async def _read(self, row: dict) -> str:
        """返回笔记存在哪一行：读到一半才发现和已有的是同一篇时，不是原来那行。"""
        key = row["key"]
        if row["path"]:
            data = await asyncio.to_thread(_file, row["path"])
            src = Source(await asyncio.to_thread(parse_pdf, data), "", pdf=data)
            src.paper.version = src.paper.version or "你选的 PDF"
        else:
            placeholder = key.startswith(("arxiv:", "web:"))         # 标题还是编号，不能拿去搜
            if key.startswith("arxiv:"):
                card = await self.web.card(key.removeprefix("arxiv:"))
                row = {**row, **card}
                self._set(key, title=card["title"], authors=card["authors"], norm=norm_title(card["title"]))
            src = await self.web.load(url=row["url"], title="" if placeholder else row["title"])
        paper = src.paper
        if paper.title and not row["item_id"] and not key.startswith("arxiv:"):
            row = {**row, "title": paper.title[:400]}
        same = next(iter(self.rows("norm = ? AND norm != '' AND key != ? AND state != 'dropped'", norm_title(row["title"]), key)), None)
        if same is None or same["state"] != "ready":
            note = await deep_read.read(self.orbit.quarantine_llm, paper, store=self.store)
            if row["path"] and paper.title:
                row = {**row, "title": paper.title[:400]}
            await self._keep(same["key"] if same else key, same or row, src, note)
        if same:                              # 贴的这篇本来就在待读里、或者读过：只留原来那一行
            self._set(key, state="dropped", asked="", asked_at=None)
        return same["key"] if same else key

    async def _keep(self, key: str, row: dict, src: Source, note: dict):
        paper, folder = src.paper, self.folder(key)
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write(folder / "text.json", json.dumps([asdict(b) for b in paper.blocks], ensure_ascii=False))
        for f in note["figures"]:
            f["files"] = await self._figure(folder, src, f)
        note["figures"] = [f for f in note["figures"] if f["files"]]
        now, authors = self.clock.now(), row["authors"] or await self._authors(src)
        note_path = self._to_vault(key, row, src, note, authors, f"{now:%Y-%m-%d}")
        self._set(key, state="ready", error="", asked="", asked_at=None, title=row["title"], norm=norm_title(row["title"]), short=note["short"],
                  authors=authors, version=paper.version, read_url=src.url, read_at=now.timestamp(), opened_at=None,
                  note_json=json.dumps(note, ensure_ascii=False), note_path=note_path)
        self._mark_item(row, "done", note_path)

    async def _authors(self, src: Source) -> str:
        """作者先问 arXiv 的摘要页：网页版常把学校名粘在人名后面（“Diyi YangStanford University”这样），分不开。"""
        if id_ := arxiv_id(src.url):
            try:
                return (await self.web.card(id_))["authors"] or src.paper.authors
            except PaperError:                    # 没连上也不耽误笔记
                pass
        return src.paper.authors

    async def _figure(self, folder: Path, src: Source, fig: dict) -> list[str]:
        """关键图存成文件，返回文件名。网页版取原图（一张图可能由几小张拼成），PDF 画整页。"""
        if src.pdf:
            images = [("png", await asyncio.to_thread(page_png, src.pdf, fig["page"]))]
        else:
            srcs = next(f.images for f in src.paper.figures if f.no == fig["no"])[:4]
            images = [x for s in srcs if (x := await self.web.image(src.url, s))]
        names = []
        for i, (kind, data) in enumerate(images, 1):
            names.append(f"fig-{fig['no']}-{i}.{kind}")
            (folder / names[-1]).write_bytes(data)
        return names

    def _to_vault(self, key: str, row: dict, src: Source, note: dict, authors: str, day: str) -> str | None:
        """知识库里存一份。重读时写回原来那个文件；用户改过的不覆盖，返回 None。"""
        root = self.orbit.cfg.vault
        if root is None:
            return None
        id_ = arxiv_id(src.url) or arxiv_id(row["url"])
        item = self.store.get_item(row["item_id"]) if row["item_id"] is not None else None
        note_id = f"paper:{safe_name((item or {}).get('ext_id') or id_ or key, 'paper', 60)}"
        old = self.db.execute("SELECT path FROM notes WHERE note_id = ?", (note_id,)).fetchone()
        name = safe_name(f"{id_} {note['short'] or row['title']}".strip(), "paper", 80)
        if old:
            path = old["path"]
        else:
            path = f"Papers/{name}.md"
            if self.db.execute("SELECT 1 FROM notes WHERE path = ?", (path,)).fetchone() or (Path(root) / path).exists():
                path = f"Papers/{name} {_short_hash(key)[:6]}.md"
        md = deep_read.to_markdown(note, key=key, title=row["title"], authors=authors, url=row["url"], read_url=src.url,
                                   version=src.paper.version, read_on=day)
        res = safe_write_vault_file(root, self.store, path, md, note_id=note_id, kind="paper", title=row["title"])
        return path if res["written"] else None

    def folder(self, key: str) -> Path:
        return self.orbit.data / safe_name(key.replace(":", "-"), "paper", 60)

    # ---------------- 给页面 ----------------
    def overview(self) -> dict:
        self.start_due()
        view = lambda r: {k: r[k] for k in ("key", "title", "short", "authors", "venue", "url", "about", "state", "error", "added_at", "read_at")} | {
            "waiting": bool(r["asked"]), "reading": r["key"] == self.now}
        return {"ready": [view(r) for r in self.rows("state = 'ready' AND opened_at IS NULL ORDER BY read_at DESC")],
                "queue": [view(r) for r in self.rows("state IN ('queued', 'failed') ORDER BY asked_at IS NULL, asked_at, state = 'failed', added_at DESC")],
                "read": [view(r) for r in self.rows("state = 'ready' AND opened_at IS NOT NULL ORDER BY opened_at DESC LIMIT 200")],
                "running": self.running(), "can_read": self.can_read(), "daily": self.daily_on(), "stock": STOCK,
                "model": getattr(self.orbit.quarantine_llm, "model", "") or "", "titles": deep_read.TITLES, "kinds": deep_read.KINDS}

    def note(self, key: str) -> dict:
        """打开一篇：给笔记，顺便记下看过了。"""
        row = self.row(key)
        if row["state"] != "ready":
            raise ToolError("这篇还没读好")
        if row["opened_at"] is None:
            self._set(key, opened_at=self.clock.time())
        out = {k: row[k] for k in ("key", "no", "title", "short", "authors", "venue", "url", "read_url", "version", "read_at", "note_path")}
        return {**out, "note": json.loads(row["note_json"])}

    def figure(self, key: str, name: str) -> str:
        """一张图的 data URL。文件名必须是笔记里记着的，不接受别的路径。"""
        names = [n for f in json.loads(self.row(key)["note_json"] or "{}").get("figures", []) for n in f["files"]]
        if name not in names:
            raise ToolError("没有这张图")
        kind = {"jpg": "jpeg", "svg": "svg+xml"}.get(name.rsplit(".", 1)[-1], name.rsplit(".", 1)[-1])
        return f"data:image/{kind};base64,{base64.b64encode((self.folder(key) / name).read_bytes()).decode()}"


def _file(path: str) -> bytes:
    try:
        return Path(path).expanduser().read_bytes()
    except OSError as e:
        raise PaperError("这个 PDF 读不到了，可能移走或删掉了") from e


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
