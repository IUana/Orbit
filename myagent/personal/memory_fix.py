"""翻到当时的原话，发现记忆记错了、记漏了：出一张卡片，用户点了才改（D101 第 2 步）。

- 原话、新写法里的数字都由代码在日志里核对：事实只认用户说的，经历也认当时的回复，引用过外部内容的不认。
- 后来改了主意不算记错：那句话之后这条又更新过的，卡片上写明，由用户分辨。
- 改 = 出一个新版本，旧的留着；改正的是同一件事，所以日期不变。/memory 改回 <编号> 能退回去。
"""
import re
import uuid
from datetime import date

from ..session import OUTSIDE
from ..tools import ToolError, params
from .actions import Action
from .cards import preview
from .clock import fmt_time
from .dates import end_named, said_numbers
from .memory.text import check_verbatim, flat, squeeze
from .origins import GONE, Spot
from .talks import MEMORY, OWNER, lines

DRAFT, KEPT = "memory_fix:", "memory_fix_kept"      # kv：等用户点头的一张；用户说过不用改的编号
LONG = 400
DIGITS = re.compile(r"\d+")


class MemoryFix:
    """memory_fix 工具、卡片上的“改”和 /memory 改回。"""

    def __init__(self, talks, embedder, show_card):
        self.talks, self.embedder, self.show_card = talks, embedder, show_card      # embedder 是取的时候才调的函数：评测和测试会换
        self.store, self.clock = talks.memory.store, talks.clock

    async def propose(self, memory: str, text: str, quote: str, at: str) -> str:
        """工具 memory_fix：只核对、只出卡片。"""
        store, m = self.store, self._current(memory)
        if m["id"] in (store.kv_get(KEPT) or []):
            raise ToolError("用户说过这条不用改，不要再提；回答照原话说就行。")
        rows, k = self._line(at)
        row, owner = rows[k], m["kind"] == "fact"
        if row.external or owner and row.who != OWNER:
            raise ToolError("改事实只能照用户自己说的那句，at 填用户那一行的编号。" if owner and not row.external else "那条回复引用过外部内容，不能照着它改记忆。")
        if check_verbatim({"quote": [quote]}, [row.text]):
            raise ToolError(f"“{flat(quote, 60)}”不在 {at} 那句话里。quote 要从那一句里原样摘。")
        text = flat(text, LONG + 1)
        if len(text) > LONG or squeeze(text) == squeeze(m["text"]):
            raise ToolError(f"text 太长，{LONG} 字以内写清楚。" if len(text) > LONG else "新写法和原来的一样，不用改。")
        # 数字只能来自原来那条、那一问一答和那天的日期
        near = [rows[j] for j in self.talks._answered(rows, Spot("lines", at=[row.i])) if not rows[j].external and (rows[j].who == OWNER or not owner)]
        day = self.talks._date(row.ts)
        known = {int(n) for n in DIGITS.findall(m["text"])} | {day.year, day.month, day.day}
        for r in near:
            known |= said_numbers(r.text, day)
        if made_up := {int(n) for n in DIGITS.findall(text)} - known:
            raise ToolError(f"新写法里的 {'、'.join(map(str, sorted(made_up)))} 在原话和原来的记忆里都没有，只写原话里有的。")
        for x in (text, quote):
            if reason := store.check_write(x):
                raise ToolError(f"这段内容不能写进记忆（{reason}）。")
        pid = uuid.uuid4().hex[:8]
        draft = {"id": pid, "memory": m["id"], "old": m["text"], "text": text, "quote": flat(quote, LONG), "session": f"main-{row.at.partition(':')[0]}.jsonl",
                 "event": row.i, "owner": owner, "day": day.isoformat(), "outside": bool(m["source"].get("tainted")) or OUTSIDE in row.who}
        store.kv_set(DRAFT + pid, draft)
        body = (f"**原来记的**（{fmt_time(m['valid_from'], with_time=False)}）\n{m['text']}\n\n**当时的原话**（{fmt_time(row.ts)}，{'你' if row.who == OWNER else 'Orbit'}说的）\n"
                f"“{draft['quote']}”\n\n**建议改成**\n{text}")
        if self._later(m, row, draft["session"]):
            body += "\n\n注意：说完这句之后，这条记忆又更新过。如果是你后来改了主意，就不算记错，点“不用改”。"
        hint = f"\n\n要改的话发 `/memory 改正 {pid}`。"
        if await self.show_card(preview("这条记忆好像记错了", body, "memory_fix", pid, "改", "不用改"), body + hint):
            return ("改正的卡片会跟在你这条回复后面，按钮是“改”和“不用改”，用户点了才改，现在还没改。"
                    "接下来先把用户问的完整答出来，照原话说；最后用一句话提记忆里哪儿记得不一样，卡片在下面。")
        return body + hint

    def _current(self, memory: str) -> dict:
        n = MEMORY.fullmatch(str(memory).strip())
        m = self.store.get(int(n[2])) if n else None
        if m is None or m["text"] == GONE:
            raise ToolError(f"没有编号 {memory} 的记忆。")
        if m["kind"] == "reflection":
            raise ToolError("归纳是推断，没有原话可对。用户觉得不对，请他用 /memory deny 否认，或者在记忆页点“不对”。")
        if m["valid_to"] is not None:
            raise ToolError("这一版已经不用了，只能改现在生效的那一版。")
        return m

    def _line(self, at: str):
        """编号 → 那段对话里能翻的几句，和是第几句。不能翻的也不能拿来改记忆。"""
        stem, _, i = str(at).strip().rpartition(":")
        name = f"main-{stem.removeprefix('main-')}.jsonl"
        session = self.talks.origins.open(name) if stem else None
        rows = lines(session, self.talks.memory.unlisted(name)) if session else []
        k = next((k for k, r in enumerate(rows) if str(r.i) == i), None)
        if k is None:
            raise ToolError(f"没有编号 {at}。先用 chat_history 打开这条记忆，at 填里面那一句的编号。")
        return rows, k

    def _later(self, m: dict, row, session: str) -> bool:
        """现在这一版是不是在那句话之后才更新成这样的。"""
        if len(self.talks.origins.versions(m)) < 2:
            return False
        src = m["source"]
        a, b = src.get("events") or (min(src.get("at") or [0]), max(src.get("at") or [-1]) + 1)
        return row.ts < m["valid_from"] and not (src.get("session") == session and a <= row.i < b)

    # ---------------- 用户点了 ----------------
    async def apply(self, pid: str) -> str | None:
        store, d = self.store, self.store.kv_get(DRAFT + pid)
        if not d:
            return None
        vec = (await self.embedder().embed([d["text"]]))[0]
        m = store.get(d["memory"])                       # 算向量的时候可能又变了，等完再看
        store.kv_set(DRAFT + pid, None)
        if m is None or m["valid_to"] is not None or m["text"] != d["old"]:
            return "这条记忆在这之后又变过了，没有改。"
        where = {"events": [d["event"], d["event"] + 1], "quote": d["quote"], "qv": 1} if d["owner"] else {"at": [d["event"]]}
        source = {"origin": m["source"].get("origin", "owner"), "session": d["session"], **where, "via": "memory_fix", **({"tainted": True} if d["outside"] else {})}
        if m["source"].get("until") and (until := end_named(d["text"], date.fromisoformat(d["day"]))):       # 一次性的事：哪天过去跟着改正后的日期走
            source["until"] = until.isoformat()
        new = store.supersede(m["id"], d["text"], importance=m["importance"], vec=vec, source=source, actor="user", reason="照原话改正", op="FIX",
                              valid_from=m["valid_from"])
        return f"已改成：{d['text']}\n旧的那版留着，要改回去发 /memory 改回 {m['kind'][0]}{new}。"

    def keep(self, pid: str) -> str | None:
        """不用改：这条以后不再提。"""
        if not (d := self.store.kv_get(DRAFT + pid)):
            return None
        self.store.kv_set(DRAFT + pid, None)
        self.store.kv_set(KEPT, sorted({*(self.store.kv_get(KEPT) or []), d["memory"]})[-200:])
        return "好，照原来的记，这条不再问。"

    async def back(self, mid: int) -> str:
        """退回以前的一版。编号是现在这版就退到上一版，是旧的那版就退到它。历史一直往后加，退回去也能再改回来。"""
        store, m = self.store, self.store.get(mid)
        versions = self.talks.origins.versions(m) if m and m["text"] != GONE else []
        now = next((v for v in reversed(versions) if v["valid_to"] is None), None)
        if now is None:
            return f"记忆 {mid} 不存在或已经失效。"
        want = m if m["id"] != now["id"] else next((v for v in reversed(versions) if v["superseded_by"] == now["id"]), None)
        if want is None:
            return "这条记忆只有一版，没有可以退回去的。"
        vec = (await self.embedder().embed([want["text"]]))[0]
        if store.get(now["id"])["valid_to"] is not None:
            return "这条记忆刚刚又变过了，没有改。"
        try:
            new = store.supersede(now["id"], want["text"], importance=want["importance"], vec=vec, source={**want["source"], "back": want["id"]},
                                  actor="user", reason="用户退回以前的一版", op="BACK", valid_from=want["valid_from"])
        except ValueError as e:
            return str(e)
        return f"已改回：{want['text']}（现在的编号是 {want['kind'][0]}{new}，每一版都还在）"

    def action(self) -> Action:
        return Action("memory_fix", "用 chat_history 翻到原话，发现一条记忆记错了、或者漏了要紧的内容时，出一张改正的卡片，用户点了才改。发现了就直接出，不要先问要不要改：卡片就是在问他。"
                      "memory 填记忆编号（f12、e34），text 是改正后的整句，quote 从原话里原样摘，at 是那句原话的编号。"
                      "用户后来改了主意、情况变了，不算记错，不要用它；只差措辞也不用。一次回答最多提一条。",
                      self.propose, params(["memory", "text", "quote", "at"], memory="string", text="string", quote="string", at="string"), auto=True)


async def on_card(gw, value: dict):
    pid = str(value.get("preview_id") or "")
    text = await gw.memory_fix.apply(pid) if value.get("action") == "accept" else gw.memory_fix.keep(pid)
    return text and {"text": text}
