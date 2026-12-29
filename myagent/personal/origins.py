"""一条记忆出自当时哪几句话（D101）。

记忆是转述，会丢细节，也会记错；原话一直在会话日志里，缺的只是从一条记忆到那几句的路：
- 事实记着处理的是哪一截日志（source.events）和核对过的原话，在那一截里一找就到；
- 经历从 D101 起记着用到了哪几句（source.at）。以前的只记了是哪段对话，用 /memory 补出处 让后台模型补标一次；
  没标上的，打开时按词现找几处，标明不一定准；
- 归纳没有原话，只有依据：由 talks.py 列出那几条，再点开其中一条。
这里只算出“第几个事件”，不拿出正文：给模型看哪些、藏哪些，是 talks.py 的事；桌面端跳转也用这一份。
"""
import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path

from ..compaction import estimate_tokens
from ..llm import parse_json
from ..session import Session
from .history import NAME_RE, NOTE_RE
from .memory.text import squeeze, tokens

log = logging.getLogger("myagent.origins")

GONE = "[已遗忘]"
SHORT, GUESS = 3, 3                  # 一截里不超过三问三答就整截给；按词找时给几处
LINE = 1500                          # 补标时每句最多给模型几个字，和整理经历时一样
AT = "$.at"

PROMPT = """你在给旧的事件记忆补出处。<talk> 是当时的对话，行首是编号；<events> 是后来从这段对话里整理出来的几条（编号: 内容）。
给每条事件写出它是从哪几行写出来的：用到的都要填，没用到的不要凑，一行都对不上就给空的。
只输出 JSON：{"events": [{"n": 0, "lines": [1, 2]}]}"""


@dataclass
class Spot:
    """how：quote 原话对上的 / turn 那一轮用户说的 / lines 整理时记下的 / whole 那一截很短，全给 / guess 按词找的，不一定准 /
    edited 用户亲手改的 / lost 日志不在了 / none 早期的，没记出处。"""
    how: str
    session: str | None = None
    at: list[int] = field(default_factory=list)


def _text(e: dict) -> str:
    return (e["raw"] if "raw" in e else e["message"].get("content") or "").strip()


def blocks(session: Session, start: float = 0, end: float = math.inf, skip=()) -> list[list[int]]:
    """一截日志里的一问一答，每个是几个事件编号。早报、提醒这类主动消息自成一段。"""
    out: list[list[int]] = []
    alone = True
    for i, e in enumerate(session.events):
        if e["type"] != "message" or e.get("aside") or not start <= e["ts"] < end or any(a <= i < b for a, b in skip):
            continue
        role = e["message"]["role"]
        if role == "user" and "raw" in e:
            out.append([i])
            alone = False
        elif role == "assistant" and _text(e):
            note = bool(NOTE_RE.match(_text(e)))
            if note or alone:
                out.append([i])
                alone = True
            else:
                out[-1].append(i)
    return out


def ranked(text: str, session: Session, parts: list[list[int]]) -> list[list[int]]:
    """和这句话共同的词最多的几段，像的在前。越少见的词越算数。"""
    said = [" ".join(_text(session.events[i]) for i in p).lower() for p in parts]
    words = {w for w in tokens(text) if len(w) > 1}
    seen = {w: n for w in words if (n := sum(w in s for s in said))}
    score = [sum(math.log(1 + len(parts) / seen[w]) for w in seen if w in s) for s in said]
    return [parts[k] for k in sorted(range(len(parts)), key=lambda k: -score[k]) if score[k] > 0]


def window(store, m: dict) -> tuple[float, float]:
    """这条经历是从日志的哪一截整理出来的：从 valid_from 到同一段对话里下一截的开头。"""
    r = store.db.execute("SELECT MIN(valid_from) FROM memories WHERE kind = 'episode' AND valid_from > ? AND json_extract(source, '$.session') = ?",
                         (m["valid_from"], m["source"]["session"])).fetchone()
    return m["valid_from"], r[0] or math.inf


class Origins:
    def __init__(self, memory, sessions: Path, clock):
        self.memory, self.store, self.sessions, self.clock = memory, memory.store, Path(sessions), clock
        self.filling = False

    def open(self, name: str) -> Session | None:
        path = self.sessions / name
        return Session(path, clock=self.clock.time) if NAME_RE.match(name) and path.is_file() else None

    def locate(self, m: dict) -> Spot:
        src, name = m["source"], m["source"].get("session")
        if not name:
            return Spot("edited" if src.get("via") == "memory_edit" else "none")
        session = self.open(name)
        if session is None:
            return Spot("lost", name)
        if src.get("at"):
            return Spot("lines", name, [i for i in src["at"] if i < len(session.events)])
        skip = self.memory.unlisted(name)
        if "events" in src:
            turns = session.user_turns(*src["events"])
            quote = squeeze(src.get("quote"))
            if quote and (hit := [t["at"] for t in turns if quote in squeeze(t["text"])]):
                return Spot("quote", name, hit)
            parts = [b for b in blocks(session, skip=skip) if any(b[0] == t["at"] for t in turns)]
            if len(parts) <= SHORT:
                return Spot("turn", name, [b[0] for b in parts])
            return Spot("guess", name, sorted(b[0] for b in ranked(m["text"], session, parts)[:GUESS]))
        parts = blocks(session, *window(self.store, m), skip=skip)
        if len(parts) <= SHORT:
            return Spot("whole", name, [i for b in parts for i in b])
        return Spot("guess", name, sorted(b[0] for b in ranked(m["text"], session, parts)[:GUESS]))

    def versions(self, m: dict) -> list[dict]:
        """这条记忆的每一版，旧的在前，彻底删除的不算。只有一版时就是它自己。"""
        found, todo = {m["id"]: m}, [m]
        while todo:
            x = todo.pop()
            near = [r["id"] for r in self.store.db.execute("SELECT id FROM memories WHERE superseded_by = ?", (x["id"],))] + [x["superseded_by"]]
            for i in near:
                if i and i not in found and (y := self.store.get(i)):
                    found[i] = y
                    todo.append(y)
        return sorted((x for x in found.values() if x["text"] != GONE), key=lambda x: x["id"])

    # ---------------- 旧的经历补标一次 ----------------
    def todo(self) -> list[dict]:
        """还没记出处、又没法整截给的经历，按“同一截对话”分组：[{session, rows: [(事件编号, 哪一句)], episodes}]。"""
        groups: dict[tuple, list[dict]] = {}
        for m in reversed(self.store.select(("episode",))):
            if m["source"].get("session") and "at" not in m["source"]:
                groups.setdefault((m["source"]["session"], m["valid_from"]), []).append(m)
        out = []
        for (name, _), found in sorted(groups.items()):
            if (session := self.open(name)) is None:
                continue
            start, end = window(self.store, found[0])
            skip = self.memory.unlisted(name)
            if len(blocks(session, start, end, skip)) <= SHORT:
                continue
            rows = [(t["at"], t) for t in session.transcript(skip=skip) if start <= t["ts"] < end]
            out.append({"session": name, "rows": rows, "episodes": found})
        return out

    @staticmethod
    def messages(group: dict) -> list[dict]:
        talk = "\n".join(f"{n}. {'用户' if t['role'] == 'user' else '助手'}: {' '.join(t['text'][:LINE].split())}" for n, (_, t) in enumerate(group["rows"], 1))
        events = "\n".join(f"{n}: {m['text']}" for n, m in enumerate(group["episodes"]))
        return [{"role": "system", "content": PROMPT}, {"role": "user", "content": f"<talk>\n{talk}\n</talk>\n\n<events>\n{events}\n</events>"}]

    def cost(self, groups: list[dict]) -> int:
        return sum(estimate_tokens(self.messages(g)) for g in groups)

    async def mark(self, group: dict) -> dict:
        """补一组。模型只给行号；编号不对、或者那几行和这条一个少见的词都不共用，就记成“没对上”，以后打开时按词找。"""
        got = parse_json(await self.memory.llm.complete(self.messages(group), json_mode=True)).get("events") or []
        cited = {x["n"]: x.get("lines") for x in got if isinstance(x, dict) and type(x.get("n")) is int}
        rows, stats = group["rows"], {"found": 0, "missed": 0}
        with self.store.db as db:
            for n, m in enumerate(group["episodes"]):
                lines = cited.get(n) if isinstance(cited.get(n), list) else []
                at = sorted({rows[k - 1][0] for k in lines if type(k) is int and 1 <= k <= len(rows)})
                if not shares(m["text"], [t["text"] for i, t in rows if i in at], [t["text"] for _, t in rows]):
                    at = []
                db.execute("UPDATE memories SET source = json_set(source, ?, json(?)) WHERE id = ?", (AT, json.dumps(at), m["id"]))
                stats["found" if at else "missed"] += 1
        return stats

    async def fill(self) -> dict:
        """把 todo() 里的都补一遍，一组一提交：断在半路，下次接着补剩下的。连着两组没做成就先停下。"""
        groups = self.todo()
        self.store.backup("d101")
        total, failed, row = {"found": 0, "missed": 0}, 0, 0
        for g in groups:
            got = await self.memory.spawn(self.mark(g), "origins")       # 和别的记忆任务排队，出错只记日志、返回 None
            if got is None:
                failed, row = failed + len(g["episodes"]), row + 1
                if row == 2:
                    break
                continue
            row = 0
            total = {k: v + got[k] for k, v in total.items()}
        return {**total, "left": sum(len(g["episodes"]) for g in self.todo()), "failed": failed}


def shares(text: str, cited: list[str], everything: list[str]) -> bool:
    """标的那几行里，有没有这条经历的词：到处都出现的词不算。"""
    said, whole = " ".join(cited).lower(), [t.lower() for t in everything]
    words = {w for w in tokens(text) if len(w) > 1 and w in said}
    return any(sum(w in t for t in whole) <= max(2, len(whole) / 3) for w in words)
