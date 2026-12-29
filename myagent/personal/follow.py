"""连带检查（D100 第 2 步）：用户改了主意，把还照着旧想法在跑的几处一起找出来，一张卡片改到底。

为什么：记忆里那一条会更新，照着它定的每日提醒、学习路径、计划文件不会，过了几天还在按老安排催人。
怎么做：抽取事实的那次调用顺便认“改了主意”（Follow 挂在 MemoryManager.watchers 上，不多一次调用）；重点清单动了也算。
代码先挑出沾边的几处，有才多调一次后台模型，逐处说留着、停掉还是改哪几个字；每一处由代码核对（places.py 管怎么停、怎么改、怎么放回去）。
点头之前什么都不改：到点的任务先读到这句话，别再催。每晚另外扫一遍写着“截至某天”、已经过了的，不调模型。
"""
import json
import logging
import re
from collections import Counter
from datetime import date

import numpy as np

from ..llm import parse_json
from ..tools import ToolError, params
from . import focus
from .actions import Action
from .cards import button, card, row
from .dates import NUMBER, end_named, number
from .ext import Section
from .focus_actions import today_only, view as list_view
from .memory.text import flat, squeeze
from .places import Place, inventory, restore

log = logging.getLogger("myagent.follow")
TODO = "follow_todo"               # kv：认出来了、还没查的改动。查完才划掉：断网、重启都不丢
ASKED = "follow_asked"             # kv：晚间已经提过的编号
SWEPT = "follow_swept"             # kv：{任务: 指纹}，过了期、已经问过的
TRIES = 5
MOST, NEAR, ALIKE = 12, 5, 0.42    # 最多给模型看几处；没有共同的词时，按意思最像的取几处、起码多像（bge-m3 上量的，换向量模型要重量）
EXCERPT, TOTAL = 900, 8000
BACK_DAYS = 14                     # 改过的几处，画像页上留多少天能还原
UNTIL = re.compile(r"(?:截至|截止到?|有效期?到)\s*[:：]?\s*(?:(\d{4})\s*[-/.年]\s*)?(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
DO = {"keep", "drop", "edit"}

NOTICE = """
还有一件事：<new_messages> 里，用户有没有改了主意——原来在做、打算做的事，现在不做了、先放一放、换成别的、推迟或提前，或者具体安排变了。
- 每条写 quote（说这个改变的那句用户原话，原样摘抄）和 what（什么变了，写清从什么变成什么，40 字以内）。
- “不……了”“改成”“推迟”说明原来就有打算：那个打算你没见过，也照样写。
- 不算：只管今天的（“今天先不学了”）、第一次说起的新打算、抱怨、提问、转述别人的事、纠正你答错的地方、对助手说话方式的要求。
- <focus> 是他的重点清单。<new_messages> 里提到了哪几件，编号写进 mentioned。
JSON 里再多写两个字段：changed：[{"quote": "...", "what": "..."}]，mentioned：[编号]，没有就写 []。"""

PROMPT = """你是连带检查器。用户改了主意，<change> 是他的原话和变化；<places> 是还照着以前的安排在跑的东西。逐条判断要不要跟着改：
- keep：和这次变化没关系，或者改了主意之后照样成立。拿不准就 keep。只是同一个领域、话题相近的，也是 keep。
- drop：专为已经做完、不做了或者先放着的那件事准备的，留着只会接着催他。
- edit：还要继续用，但里面写着旧的说法。edits 里每条：old 从内容里原样摘抄要换掉的那几个字（一行之内，在内容里只出现一次），new 是换成什么（要删掉就写空的）。
  只换过时的那几个字，别的一个字不动；new 里的日期和数字只能是他说过的，他没说清楚的不要替他定，也不要加他没说过的安排。
- 后面标着“只能停”的不能 edit，标着“只能改字”的不能 drop。
- why：为什么，20 字以内。keep 不用写。
- for：它是为 <focus> 里哪一件服务的，写那件的编号；都不是就写 null。
每条都要写。只输出 JSON：{{"places": [{{"i": 0, "do": "keep", "for": null}}, {{"i": 1, "do": "edit", "edits": [{{"old": "...", "new": "..."}}], "why": "...", "for": 2}}]}}
今天是 {today}。"""


# ---------------- 存着的改动 ----------------
def _change(r) -> dict:
    return {**dict(r), "places": json.loads(r["places"])}


def changes(store, *states) -> list[dict]:
    rows = store.db.execute(f"SELECT * FROM plan_changes WHERE state IN ({','.join('?' * len(states))}) ORDER BY id", states)
    return [_change(r) for r in rows]


def _get(store, change_id) -> dict:
    n = str(change_id or "").strip()
    r = store.db.execute("SELECT * FROM plan_changes WHERE id = ?", (int(n) if n.isdigit() else -1,)).fetchone()
    if r is None:
        raise ToolError(f"没有编号 {n or '（没写）'} 的改动，发 /重点 看还有哪些没改。")
    return _change(r)


def _save(store, clock, c: dict):
    with store.db:
        store.db.execute("UPDATE plan_changes SET places = ?, state = ?, closed_at = ? WHERE id = ?",
                         (json.dumps(c["places"], ensure_ascii=False), c["state"], None if c["state"] == "open" else clock.time(), c["id"]))


def left(c: dict) -> list[int]:
    """还等着用户点头的是第几处（从 1 数）。"""
    return [n for n, x in enumerate(c["places"], 1) if x["state"] == "open"]


def pending(store, key: str) -> tuple[dict, dict] | None:
    """这一处有没有还没点头的改动。"""
    return next(((c, x) for c in reversed(changes(store, "open")) for x in c["places"] if x["key"] == key and x["state"] == "open"), None)


def stopping(store) -> set[str]:
    """等着用户点头停掉的：今日计划先不排。"""
    return {x["key"] for c in changes(store, "open") for x in c["places"] if x["state"] == "open" and x["do"] == "drop"}


def note(store, job) -> str:
    """到点了、用户还没点头：告诉任务他改了主意；照发原文的提醒，跟一句给用户看的。"""
    if (got := pending(store, f"job:{job.id}")) is None:
        return ""
    c, x = got
    if job.handler == "reminder":
        return f"（你说过“{c['quote']}”，这条还没改：发 `/重点 改 {c['id']}`）" if c["quote"] else f"（{c['what']}：发 `/重点 改 {c['id']}`）"
    about = f"用户说过“{c['quote']}”" if c["quote"] else c["what"]
    then = "这个任务可能要停掉" if x["do"] == "drop" else "这个任务里有旧的说法：" + "；".join(f"“{e['old']}”现在是“{e['new']}”" for e in x["edits"])
    return f"{about}。{then}，他还没点头。先照他现在的说法来，别再催已经放下的事；除了那件事没有别的可说，就只输出 NO_REPLY"


# ---------------- 给人看 ----------------
def line(x: dict) -> str:
    name = f"**{x['name']}**"
    if x["state"] == "tip":
        return f"{name}：{x['why']}" + "".join(f"。建议把「{e['old']}」换成「{e['new'] or '（删掉）'}」" for e in x["edits"])
    if x["do"] == "drop":
        return f"{name}{x['stop_word']}" + (f"（{x['why']}）" if x["why"] else "") + (f"\n　{flat(x['text'], 60)}" if x["text"] else "")
    return f"{name}\n　" + "\n　".join(f"「{e['old']}」→「{e['new'] or '（删掉）'}」" for e in x["edits"])


def body(c: dict, only=None) -> str:
    return "\n".join(f"{n}. {line(x)}" for n, x in enumerate(c["places"], 1) if only is None or n in only)


def title(c: dict) -> str:
    said = f"你说“{flat(c['quote'], 50)}”" if c["quote"] else c["what"]
    return f"{said}，这几处还是旧的" if c["quote"] and c["state"] != "done" else said


def how(c: dict) -> str:
    return f"都改发 `/重点 改 {c['id']}`，只改几处写上序号（`/重点 改 {c['id']} 1 3`），不改发 `/重点 不改 {c['id']}`。"


def offer(c: dict) -> tuple[dict, str]:
    press = lambda label, action, style="default": button(label, style, kind="follow", action=action, change=c["id"])
    many, live = len(left(c)) > 1, bool(left(c))
    buttons = [press("都改" if many else "改", "all", "primary"), *([press("挑着改", "pick")] if many else []), press("都不改" if many else "不改", "none")] if live else []
    return card(title(c), body(c), *buttons), f"**{title(c)}**\n{body(c)}" + (f"\n{how(c)}" if live else "")


def pick_card(c: dict) -> tuple[dict, str]:
    """一处一处问：各个渠道的卡片点过一次就收起来，不能在一张上连着点。"""
    n, more = left(c)[0], len(left(c)) > 1
    press = lambda label, action, style="default": button(label, style, kind="follow", action=action, change=c["id"], n=n)
    text = f"第 {n} 处：{line(c['places'][n - 1])}"
    return card(f"还有 {len(left(c))} 处", text, press("改", "yes", "primary"), press("这处不改", "no"), *([press("剩下的都不改", "none")] if more else [])), f"{text}\n{how(c)}"


def view(store, clock) -> list[dict]:
    """画像页：等着点头的，和最近改好、还能放回去的。"""
    rows = [*changes(store, "open"), *(c for c in changes(store, "done") if c["closed_at"] > clock.time() - BACK_DAYS * 86400)]
    return [{"id": c["id"], "state": c["state"], "title": title(c),
             "places": [{"n": n, "state": x["state"], "text": line(x).replace("**", "")} for n, x in enumerate(c["places"], 1)]} for c in rows]


def focus_view(store, clock) -> dict:
    """画像页最上面那一块：重点清单、等着点头的草稿、还没跟着改的几处。"""
    return {**list_view(store, clock), "changes": view(store, clock)}


class Follow:
    """网关挂一个：认改动、查连带、发卡片、照着改、放回去。"""

    def __init__(self, gw):
        self.gw, self.store, self.clock = gw, gw.memory.store, gw.clock
        self.task = None

    # ---------------- 认：搭抽取事实的那次调用 ----------------
    def prompt(self) -> tuple[str, str]:
        listed = "\n".join(f"[{x['id']}] {x['text']}（{focus.LEVELS[x['level']]}）" for x in focus.items(self.store))
        return NOTICE, f"\n\n<focus>\n{listed or '（无）'}\n</focus>"

    def take(self, got: dict, session, said: list[str]):
        mentioned = {str(i) for i in (got["mentioned"] if isinstance(got.get("mentioned"), list) else [])}
        focus.seen(self.store, self.clock, mentioned)
        about = "、".join(x["text"] for x in focus.items(self.store) if str(x["id"]) in mentioned)      # 清单上的叫法和他嘴上说的常常不一样，找的时候都用
        for x in [x for x in (got["changed"] if isinstance(got.get("changed"), list) else []) if isinstance(x, dict)][:3]:
            quote = flat(x.get("quote"), focus.QUOTE_MAX)
            whole = next((t for t in said if len(squeeze(quote)) >= 4 and squeeze(quote) in squeeze(t)), None)
            if whole and flat(x.get("what")) and not today_only(quote) and not self.store.check_write(f"{quote} {x['what']}"):
                self.add(quote, flat(x["what"], 60), about=about)
        self.wake()

    def focus_changed(self, got: dict) -> str:
        """重点清单动了：放下、做完、换主线、改日期的往下查；只是新添一件的不用。撤回了的不查。返回要跟用户补一句的话。"""
        if "before" in got:
            return self._undone(got)
        x, moved, was = got["item"], got["moved"], got["was"]
        if x["level"] in ("main", "side") and was in ("parked", "done"):
            self._offer_back(x)
        if moved or (x["level"] in ("parked", "done") and was != x["level"]) or (was and got.get("until_was") != x["until"]):
            self.add(x["quote"], focus.told(got).rstrip("。"), [x["id"], *([moved["id"]] if moved else [])], by="focus")
        if not self.gw.busy():                  # 对话的一轮里先等着：抽取时还会再认一遍，一起查
            self.wake()
        return ""

    def add(self, quote: str, what: str, items=(), by: str = "said", about: str = ""):
        """同一句话清单里已经记过，抽取时又认出来一次：只留一份。"""
        todo, q = self.store.kv_get(TODO) or [], squeeze(quote)
        same = lambda other: bool(q and other) and (q in squeeze(other) or squeeze(other) in q)
        if by == "said" and (any(same(t["quote"]) for t in todo) or any(same(c["quote"]) and c["at"] > self.clock.time() - 86400 for c in changes(self.store, "open", "done", "no"))):
            return
        self.store.kv_set(TODO, [*todo, {"quote": quote, "what": what, "items": list(items), "about": about, "origin": self.gw.asked_from() or "local", "tries": 0}])

    def _undone(self, got: dict) -> str:
        """清单撤回了：为它查出来、还没点头的不用问了；已经跟着改了的，告诉用户怎么放回去。"""
        ids = {int(k) for k in json.loads(got["before"])}
        self.store.kv_set(TODO, [t for t in self.store.kv_get(TODO) or [] if not ids & set(t["items"])])
        for c in changes(self.store, "open"):
            if c["item"] in ids:
                _save(self.store, self.clock, {**c, "state": "no"})
        done = next((c for c in reversed(changes(self.store, "done")) if c["item"] in ids and c["at"] >= got["at"]), None)
        return f"跟着改过的几处还没放回去，要放回去发 `/重点 还原 {done['id']}`。" if done else ""

    def _offer_back(self, x: dict):
        """放下的又捡起来：上次因为放下它停掉的，问一句要不要放回去。"""
        if c := next((c for c in reversed(changes(self.store, "done")) if c["item"] == x["id"]), None):
            done = [n for n, p in enumerate(c["places"], 1) if p["state"] == "done"]
            text = f"上次放下它的时候改过这几处：\n{body(c, done)}"
            self.gw.recovery.bring(card(f"「{x['text']}」又开始了，要放回去吗？", text, button("都放回去", "primary", kind="follow", action="back", change=c["id"]),
                                        button("不用", kind="follow", action="leave", change=c["id"])), f"{text}\n要放回去发 `/重点 还原 {c['id']}`。", self.gw.asked_from() or "local")

    # ---------------- 查 ----------------
    def wake(self):
        """后台查一遍，排在正在抽取的后面。"""
        if self.store.kv_get(TODO) and (self.task is None or self.task.done()):
            self.task = self.gw.memory.spawn(self.run(), "follow")

    async def run(self):
        while todo := self.store.kv_get(TODO):
            try:
                rows = await self.look(todo)
            except Exception:
                now = self.store.kv_get(TODO) or []       # 没查成（多半是断网）：留着，每小时再试；总是不成的不留
                self.store.kv_set(TODO, [t for t in ({**t, "tries": t["tries"] + (t in todo)} for t in now) if t["tries"] < TRIES])
                raise
            self.put(todo, rows)

    async def look(self, todo: list[dict]) -> list[dict]:
        """改动 → 要跟着改的几处。没有沾边的就不调模型。"""
        places = await self.near(todo, inventory(self.gw))
        return await self.judge(todo, places) if places else []

    async def near(self, todo: list[dict], places: list[Place]) -> list[Place]:
        """后台标过归哪一件的、有共同的词的、意思相近的，合起来最多 MOST 处；任务和它点了名的计划文件一起算。"""
        links, ids = self.store.kv_get(focus.LINKS) or {}, {i for t in todo for i in t["items"]}
        asked = " ".join(f"{t['what']} {t['quote']} {t.get('about', '')}" for t in todo)
        words = focus.terms(asked)
        busy = {x["key"] for c in changes(self.store, "open") for x in c["places"] if x["state"] == "open" and x["do"] == "drop"}
        places = [p for p in places if p.key not in busy]               # 已经在问要不要停的，不问第二遍
        score = {p.key: 10 * (links.get(p.key) in ids if ids else False) + len(words & focus.terms(f"{p.title} {p.text[:4000]}")) for p in places}
        hit = [p for p in places if score[p.key]]
        rest = [p for p in places if not score[p.key] and not p.key.startswith("file:")]
        if rest:
            vecs = await self.gw.memory.embedder.embed([asked, *(f"{p.title} {p.text[:300]}" for p in rest)])
            alike = np.asarray(vecs[1:]) @ np.asarray(vecs[0])
            hit += [rest[i] for i in np.argsort(-alike)[:NEAR] if alike[i] >= ALIKE]
        named, files = " ".join(p.text for p in hit if p.key.startswith("job:")), [p.title for p in hit if p.key.startswith("file:")]
        hit += [p for p in places if p not in hit and (p.title in named if p.key.startswith("file:") else p.key.startswith("job:") and any(f in p.text for f in files))]
        return sorted(hit, key=lambda p: -score[p.key])[:MOST]

    async def judge(self, todo: list[dict], places: list[Place]) -> list[dict]:
        words, shown, room = focus.terms(" ".join(f"{t['what']} {t['quote']} {t.get('about', '')}" for t in todo)), [], TOTAL
        for i, p in enumerate(places):
            text = _excerpt(p.text, words)[:max(200, min(EXCERPT, room))].strip()
            room -= len(text)
            only = "（只能停）" if p.write is None else "（只能改字）" if p.stop is None else ""
            shown.append(f"[{i}] {p.name}{only}\n{text}")
        change = "\n".join(f"- 原话：“{t['quote'] or '（没有）'}”；变化：{t['what']}" for t in todo)
        raw = await self.gw.memory.llm.complete([
            {"role": "system", "content": PROMPT.format(today=self.clock.now().date())},
            {"role": "user", "content": f"<change>\n{change}\n</change>{self.prompt()[1]}\n\n<places>\n" + "\n\n".join(shown) + "\n</places>"}], json_mode=True)
        got = parse_json(raw).get("places")
        out, links = [], dict(self.store.kv_get(focus.LINKS) or {})
        live = {x["id"] for x in focus.items(self.store, *focus.LEVELS)}
        for x in [x for x in (got if isinstance(got, list) else []) if isinstance(x, dict) and x.get("i") in range(len(places))]:
            p = places[x["i"]]
            if live and p.key.partition(":")[0] in ("job", "task") and "for" in x and (x["for"] is None or x["for"] in live):
                links[p.key] = x["for"]                                 # 顺便记住它归哪一件，早报和到期时照这个认
            if p.key not in {o["key"] for o in out} and (r := self.check(p, x, todo)):
                out.append(r)
        self.store.kv_set(focus.LINKS, links)
        return sorted(out, key=lambda r: r["state"] == "tip")

    def check(self, p: Place, x: dict, todo: list[dict]) -> dict | None:
        """模型说的逐处核对：能不能停、摘的字在不在、换成的日期和数字他说过没有。"""
        base = {"key": p.key, "name": p.name, "do": x.get("do"), "edits": [], "why": flat(x.get("why"), 40), "mark": p.mark(), "stop_word": p.stop_word,
                "state": "open", "text": "" if p.title else flat(p.text, 80)}
        if x.get("do") == "drop" and p.stop and not p.hands_off:
            return base
        if x.get("do") != "edit" or p.write is None:
            return {**base, "state": "tip", "why": f"{p.hands_off}。它是照旧安排写的"} if x.get("do") == "drop" and p.hands_off else None
        edits, new = [], p.text
        for e in [e for e in (x.get("edits") if isinstance(x.get("edits"), list) else []) if isinstance(e, dict)][:6]:
            old, to = str(e.get("old") or ""), str(e.get("new") or "")
            if not old.strip() or old == to or "\n" in old + to or new.count(old) != 1 or len(to) > len(old) + 60 or self.store.check_write(to or "无"):
                continue
            new = new.replace(old, to)
            edits.append({"old": old, "new": to})
        if not edits:
            return None
        if p.hands_off:
            return {**base, "edits": edits, "state": "tip", "why": p.hands_off}
        if unsaid := _numbers(" ".join(e["new"] for e in edits)) - _numbers(p.text) - self._said(todo):
            return {**base, "state": "tip", "why": f"里面的日期或数字要换（{'、'.join(map(str, sorted(unsaid)))}？），你说个准的我再改"}
        return {**base, "edits": edits, "new": new} if p.fits(new) else None

    def _said(self, todo) -> set[int]:
        """他说过的数字，“下周五”“十号”也换算出来。"""
        out, today = set(), self.clock.now().date()
        for t in todo:
            said = f"{t['quote']} {t['what'] if t['items'] else ''}"         # 清单改动的说法是代码写的，日期核对过
            out |= _numbers(said) | {number(n) for n in re.findall(NUMBER, said)}
            if day := end_named(said, today):
                out |= {day.year, day.month, day.day}
        return out

    def put(self, todo: list[dict], rows: list[dict]):
        """存好再划掉待查的，然后发卡片。已经在别的卡片上问着的那一处，换成这一次的说法。"""
        now, quotes = self.clock.time(), list(dict.fromkeys(t["quote"] for t in todo if t["quote"]))
        with self.store.db:
            self.store.kv_set(TODO, [t for t in self.store.kv_get(TODO) or [] if t not in todo])
            if not rows:
                return
            for c in changes(self.store, "open"):
                again = [x for x in c["places"] if x["state"] == "open" and x["key"] in {r["key"] for r in rows}]
                for x in again:
                    x["state"] = "no"
                if again:
                    _save(self.store, self.clock, {**c, "state": "open" if left(c) else "no"})
            items = [i for t in todo for i in t["items"]]
            n = self.store.db.execute("INSERT INTO plan_changes(at, quote, what, item, origin, places, state) VALUES(?,?,?,?,?,?,?)",
                                      (now, "；".join(quotes), "；".join(t["what"] for t in todo), items[-1] if items else None, todo[-1]["origin"],
                                       json.dumps(rows, ensure_ascii=False), "open" if any(r["state"] == "open" for r in rows) else "no")).lastrowid
        c = _get(self.store, n)
        self.gw.recovery.bring(*offer(c), c["origin"])

    # ---------------- 改和放回去 ----------------
    def apply(self, change_id, only=None, *, rest: bool = True) -> tuple[dict, str]:
        """照着改。only：只改第几处；rest：没点名的算不改。一处一存，中间断了，改过的都记着怎么放回去。"""
        c = _get(self.store, change_id)
        if c["state"] != "open":
            raise ToolError("这几处已经处理过了。")
        if only and (bad := set(only) - set(left(c))):
            raise ToolError(f"没有第 {'、'.join(map(str, sorted(bad)))} 处可以改。")
        now, said = {p.key: p for p in inventory(self.gw)}, []
        why = f"{self.clock.now():%Y-%m-%d} 起不照这份做了" + (f"：“{c['quote']}”" if c["quote"] else "")
        for n in left(c):
            x = c["places"][n - 1]
            if only and n not in only:
                x["state"] = "no" if rest else "open"
                continue
            p = now.get(x["key"])
            try:
                if p is None:
                    raise ToolError("已经没有了")
                if p.mark() != x["mark"]:
                    raise ToolError("后来又改过，没有动")
                x["undo"] = p.stop(why) if x["do"] == "drop" else p.write(x["new"])
                x["state"] = "done"
                said.append(f"{x['name']}{x['stop_word'] if x['do'] == 'drop' else '改好了'}")
            except (ToolError, ValueError, OSError) as e:
                x["state"], reason = "failed", str(e)
                said.append(f"{x['name']}{reason}")
            _save(self.store, self.clock, c)
        c["state"] = "open" if left(c) else "done" if any(x["state"] == "done" for x in c["places"]) else "no"
        _save(self.store, self.clock, c)
        return c, "；".join(said) + "。"

    def skip(self, change_id, only=None) -> dict:
        c = _get(self.store, change_id)
        if c["state"] != "open":
            raise ToolError("这几处已经处理过了。")
        for n in left(c):
            if only is None or n in only:
                c["places"][n - 1]["state"] = "no"
        c["state"] = "open" if left(c) else "done" if any(x["state"] == "done" for x in c["places"]) else "no"
        _save(self.store, self.clock, c)
        return c

    def back(self, change_id) -> str:
        """改过的几处放回原样，后改的先放。"""
        c, said = _get(self.store, change_id), []
        done = [x for x in reversed(c["places"]) if x["state"] == "done"]
        if not done:
            raise ToolError("没有能放回去的。")
        for x in done:
            try:
                restore(self.gw, x["key"], x["undo"])
                x["state"] = "undone"
                said.append(f"{x['name']}放回去了")
            except (ToolError, ValueError, OSError) as e:
                said.append(f"{x['name']}{e}")
            _save(self.store, self.clock, c)
        if not any(x["state"] == "done" for x in c["places"]):
            _save(self.store, self.clock, {**c, "state": "undone"})
        return "；".join(said) + "。"

    async def on_card(self, value: dict) -> dict:
        act, n, show = value.get("action"), value.get("n"), None
        try:
            if act == "leave":
                return {"text": "好，不放回去。"}
            if act == "back":
                return {"text": self.back(value.get("change")), "tell": True}
            if act == "pick":
                c, text = _get(self.store, value.get("change")), "一处一处来。"
                if not left(c):
                    raise ToolError("这几处已经处理过了。")
            elif act in ("none", "no"):
                c, text = self.skip(value.get("change"), [n] if act == "no" else None), "好，不改。"
            else:
                c, text = self.apply(value.get("change"), [n] if act == "yes" else None, rest=False)
        except ToolError as e:
            return {"text": str(e), "tell": True}
        if act in ("pick", "yes", "no") and left(c):
            show = pick_card(c)
        elif c["state"] == "done":
            done = [i for i, x in enumerate(c["places"], 1) if x["state"] == "done"]
            show = card("改好了", body(c, done), button("放回原样", kind="follow", action="back", change=c["id"])), f"要放回原样，发 `/重点 还原 {c['id']}`。"
        if show:
            self.gw.spawn(self.gw._show_card(*show, channel=value.get("channel")), name="follow-card")
        return {"text": text}

    # ---------------- 每晚兜底 ----------------
    def sweep(self):
        """名字或开头写着“截至某天”、那天已经到了的任务，问一句停不停。不调模型，同一份只问一次。"""
        today, swept = self.clock.now().date(), self.store.kv_get(SWEPT) or {}
        rows = []
        for p in inventory(self.gw):
            if p.key.startswith("job:") and swept.get(p.key) != p.mark() and (day := _expired(p.text[:120], today)) and not pending(self.store, p.key):
                rows.append({"key": p.key, "name": p.name, "do": "drop", "edits": [], "why": f"写着截至 {day.month} 月 {day.day} 日", "mark": p.mark(),
                             "stop_word": p.stop_word, "state": "open", "text": ""})
        if rows:
            with self.store.db:
                self.store.kv_set(SWEPT, {**swept, **{r["key"]: r["mark"] for r in rows}})
                self.store.db.execute("INSERT INTO plan_changes(at, quote, what, origin, places, state) VALUES(?, '', ?, 'sweep', ?, 'open')",
                                      (self.clock.time(), "这几个任务写的日子到了，还要留着吗？", json.dumps(rows, ensure_ascii=False)))

    def evening(self) -> Section | None:
        """晚间消息里：到了日子的任务，和发过卡片、过了几个小时还没点头的。每一份只提一次。"""
        self.sweep()
        asked = self.store.kv_get(ASKED) or []
        due = [c for c in changes(self.store, "open") if c["id"] not in asked and (c["origin"] == "sweep" or c["at"] < self.clock.time() - 3 * 3600)][:3]
        if not due:
            return None
        press = lambda c, label, action, style="default": button(label, style, kind="follow", action=action, change=c["id"])
        return Section("\n".join(f"**🔁 {title(c)}**\n{body(c, left(c))}\n{how(c)}" for c in due),
                       [row(press(c, "都改" if c["origin"] != "sweep" else "停掉", "all", "primary"), press(c, "不改" if c["origin"] != "sweep" else "留着", "none")) for c in due],
                       sent=lambda: self.store.kv_set(ASKED, [*asked, *(c["id"] for c in due)][-50:]))

    # ---------------- 命令和页面 ----------------
    def actions(self):
        def picked(arg: str, verb: str) -> dict | None:
            head, _, tail = arg.strip().partition(" ")
            nums = re.findall(r"\d+", tail)
            return {"change": nums[0], "only": ",".join(nums[1:])} if head == verb and nums else None
        numbers = lambda only: [int(n) for n in re.findall(r"\d+", str(only))] or None

        def follow_apply(change, only: str = "") -> str:
            c, said = self.apply(change, numbers(only))
            return said + (f"\n要放回原样，发 `/重点 还原 {c['id']}`。" if c["state"] == "done" else "")

        def follow_skip(change, only: str = "") -> str:
            self.skip(change, numbers(only))
            return "好，不改。"
        typed = dict(schema=params([]), command="/重点", nl=False)
        return [Action("follow_apply", "", follow_apply, parse=lambda a: picked(a, "改"), **typed),
                Action("follow_skip", "", follow_skip, parse=lambda a: picked(a, "不改"), **typed),
                Action("follow_back", "", lambda change, only="": self.back(change), parse=lambda a: picked(a, "还原"), **typed)]


def on_card(gw, value: dict):
    return gw.follow.on_card(value)


def listing(store) -> str:
    """/重点 下面跟着的：还没改的几处。"""
    return "\n".join(f"\n**{title(c)}**\n{body(c, left(c))}\n{how(c)}" for c in changes(store, "open"))


# ---------------- 小工具 ----------------
def _numbers(text: str) -> set[int]:
    return {int(n) for n in re.findall(r"\d+", text)}


def _excerpt(text: str, words: set[str]) -> str:
    """长的只给沾边的那几行和前后各一行，开头两行总是带着。"""
    if len(text) <= EXCERPT:
        return text
    rows = text.splitlines()
    score = Counter({i: len(words & focus.terms(t)) for i, t in enumerate(rows)})
    keep, size = {0, 1}, 0
    for i, n in score.most_common():
        if not n or size > EXCERPT:
            break
        keep |= {i - 1, i, i + 1}
        size += len(rows[i])
    keep = sorted(i for i in keep if 0 <= i < len(rows))
    return "\n".join(("…\n" if a and a - 1 != b else "") + rows[a][:300] for a, b in zip(keep, [-1, *keep]))


def _expired(text: str, today: date) -> date | None:
    """写着的截至日到了没有。没写年份的取离今天最近的那一年。"""
    found = []
    for y, m, d in UNTIL.findall(text):
        for year in ([int(y)] if y else (today.year - 1, today.year, today.year + 1)):
            try:
                found.append(date(year, int(m), int(d)))
            except ValueError:
                continue
    day = min(found, key=lambda x: abs((x - today).days), default=None)
    return day if day and day <= today else None
