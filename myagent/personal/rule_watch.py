"""规则守住了没有（D89 第 2 次）：数再犯了几次、下次提醒、犯满三次找用户商量，以及没说“以后”但说了两次的纠正。

- 再犯有两种，分开记：代码查出的（回复里有没有表格这类看字面就知道的），和用户指出的（“又没先说直觉”，代码查不出）。
  用户指出的正好是代码刚查出的那一次，就并成一次。
- 聊天的回复发出去就不重写：记一次，接下来几轮同场合的话，把规则和“上次没做到”放在用户那句话旁边（<context> 之后，不进 system prompt）。
- 查错比漏查更烦人：带条件的（“内容少就别用表格”）、只管一部分的（“结论 50 字以内”）、用户这一轮自己要的，都不算。
- 没说“以后”的纠正只管当时那段对话。换了对话又说一次，才出一张卡片问要不要记成规则。认“是不是同一件事”搭在后台抽取事实的
  那次模型调用里，不多花一次；原话照样由代码核对（不变量 3），记不记由用户点。
"""
import json
import re
from functools import partial

from ..tools import ToolError
from . import rules
from .cards import button, card, row
from .ext import Section
from .memory.text import flat, squeeze

STRIKES = 3                 # 犯满几次找用户商量
CARRY = 5                   # 没做到之后，带着提醒几轮
TALK_FOR = 2 * 86400        # 商量之后多久之内，“换成……”不用再说“以后”
HINT_DAYS, KNOWN_HINTS = 60, 20
NUDGE, TALK = "rule_nudge", "rule_talk"      # kv：{规则: 还带几轮}；{id: 正在商量哪条, at, left: 还提示几轮}


# ---------------- 代码查得出的 ----------------
TABLE = re.compile(r"^\s*\|?.*\|.*\n\s*\|?\s*:?-{3,}[\s:|-]*$", re.M)
EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-⛿✅✨❌❓-❗❤⭐]")
BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.、)])\s+\S", re.M)
# 规则里怎么叫它 → （回复里有没有，记成什么，用户这一轮自己要了就不算）
FORMS = {
    "表格": (TABLE.search, "用了表格", r"表格|对比表|列表|做个表|一张表"),
    "emoji|表情(?:符号|包)?|颜文字": (EMOJI.search, "用了表情", r"emoji|表情"),
    "加粗|粗体": (re.compile(r"\*\*[^*\n]+\*\*").search, "用了加粗", r"加粗|粗体|标出|重点"),
    "(?:小|大|多级|分级)?标题": (re.compile(r"^#{1,6}\s", re.M).search, "用了标题", r"标题|大纲|笔记|文档"),
    "列表|分点|要点|项目符号|序号": (lambda t: len(BULLET.findall(t)) >= 3, "列成了一条一条", r"列|分点|要点|步骤|清单|几条|哪些"),
    "代码块": (re.compile(r"```").search, "用了代码块", r"代码|命令|脚本"),
    "感叹号": (re.compile(r"[！!]").search, "用了感叹号", r"感叹号"),
}
_ANY = "|".join(FORMS)
_NEVER = (r"(?:不要|不用|不许|不准|别再|别|不|禁止|去掉)(?:再|总是|老是|老|动不动就|随便|用|写|画|出现|带|加|发|放|列|做|搞|使用|输出|给我|打|弄|成|任何|\s)*"
          rf"(?:(?:{_ANY})[、和或及跟与]\s*)*(?:{{}})(?!党)")
NEVER = {re.compile(_NEVER.format(term), re.I): how for term, how in FORMS.items()}
# 这几样说明规则带条件，或者只管一部分：代码不查
VAGUE = re.compile(r"如果|除非|要是|必要|尽量|除了|以外|之外|的话|(?<![暂同随及平])时|就[别不]|太|过多|过长")
PART = re.compile(r"标题|开头|结尾|结论|总结|摘要|导语|第一|每[段条点句个篇]|一句")
LIMIT = re.compile(r"(?:不超过|别超过|不要超过|最多|控制在|限制在)\s*(\d{2,4})\s*个?字|(\d{2,4})\s*个?字\s*(?:以内|之内|内|以下)")
CHINESE = re.compile(r"(?:用|说|讲)中文(?:回答|回复|回|说|讲|交流|沟通)?$")
PHRASE = re.compile(r"(?:不要|别再|别|不许|不准|不)[^，。；“「\"叫称]{0,6}[“「\"]([^”」\"]{1,20})[”」\"]")
_CODE = re.compile(r"```.*?(?:```|\Z)", re.S)
_HAN, _LATIN = re.compile(r"[一-鿿]"), re.compile(r"[A-Za-z0-9_]+")


def _form(found, what, asked, reply, said) -> str:
    return what if found(reply) and not re.search(asked, said, re.I) else ""


def _length(limit, reply, said) -> str:
    """中文按字、英文按词。超出两成以内不计较。"""
    n = len(_HAN.findall(reply)) + len(_LATIN.findall(reply))
    asked = re.search(r"详细|展开|完整|全部|长一点|多写|具体|全文|写一篇|\d\s*字", said)
    return f"写了约 {n} 字" if n > limit * 1.2 and not asked else ""


def _chinese(reply, said) -> str:
    han, latin = len(_HAN.findall(reply)), len(_LATIN.findall(reply))
    return "没有用中文" if latin >= 30 and han < latin * 0.2 and not re.search(r"英文|英语|翻译|english|translat", said, re.I) else ""


def _phrase(word, at_start, reply, said) -> str:
    hit = reply.lstrip("*#> \n").startswith(word) if at_start else rules.mentions(reply, word)
    return f"又说了“{word}”" if hit and not rules.mentions(said, word) else ""


def checks(text: str) -> list:
    """从规则的字面推出代码能查的几样，每样是一个 (回复, 用户这一轮的话) → 怎么没做到。推不出来就是空的，只能靠用户指出。"""
    if VAGUE.search(text):
        return []
    out = [partial(_form, *how) for pat, how in NEVER.items() if pat.search(text)]
    if (m := LIMIT.search(text)) and not PART.search(text):
        out.append(partial(_length, int(m[1] or m[2])))
    if CHINESE.search(text):
        out.append(_chinese)
    return out + [partial(_phrase, w, "开头" in text) for w in PHRASE.findall(text)]


def broken(text: str, reply: str, said: str) -> str:
    """这条回复有没有违反规则，违反了说清是哪样。代码块里的不算，除非规则管的就是代码块。"""
    prose = _CODE.sub("", reply)
    return next((what for c in checks(text) if (what := c(reply if "代码块" in text else prose, said))), "")


ASKING = re.compile(r"讲讲|讲一下|讲解|解释|什么是|是什么|是啥|为什么|为啥|怎么理解|原理|区别|概念|推导|证明|什么意思|含义")
NOTING = re.compile(r"笔记|沉淀|知识卡|整理成|写进")


def fits(occasion: str, said: str) -> bool:
    """用户这句话算不算这种场合。只用来决定数不数、提不提醒，规则本身一直在 system prompt 里，判错了也不会漏掉规则。"""
    if occasion == "notes":
        return bool(NOTING.search(said))
    return occasion == "reply" or occasion in ("explain", "task") and bool(ASKING.search(said)) == (occasion == "explain")


# ---------------- 记一次 ----------------
def _record(store, clock, rule_id: int, by: str, *, session: str, at: float, what="", quote=""):
    with store.db:
        store.db.execute("INSERT INTO rule_breaks(rule_id, by, ts, session, at, what, quote) VALUES(?,?,?,?,?,?,?)",
                         (rule_id, by, clock.time(), session, at, what, quote))
    store.kv_set(NUDGE, {**(store.kv_get(NUDGE) or {}), str(rule_id): CARRY})


def after_turn(store, clock, turn):
    """一轮结束后查一遍刚发出去的回复。这一轮里才定的规则不查，下一轮才写进 system prompt。"""
    said = turn.session.user_turns(turn.start) if turn.from_user and turn.reply and not turn.error else []
    if not said:
        return
    text = "\n".join(t["text"] for t in said)
    acted = any((e.get("message") or {}).get("tool_calls") for e in turn.session.events[turn.start:])
    for r in rules.current(store):
        if r["created_at"] < said[0]["ts"] and fits(r["occasion"], text) and (acted or r["occasion"] != "task"):
            if what := broken(r["text"], turn.reply, text):
                _record(store, clock, r["id"], "code", session=turn.session.path.name, at=said[-1]["ts"], what=what)


def pointed(store, clock, r: dict, quote: str, session) -> bool:
    """用户说这条又没照做，说的是上一条回复；quote 空着是用户自己敲的命令，说的是眼前这条。
    一次没做到只算一次（按那条回复答的是哪句话认）：代码刚查出过的并进去，后台抽取再认出同一句也不重复。"""
    turns, q = session.user_turns(), squeeze(quote)
    n = next((i for i in range(len(turns) - 1, -1, -1) if q in squeeze(turns[i]["text"])), None)
    if n is None or r["created_at"] >= turns[n]["ts"]:       # 定规则的就是这句话，不算抱怨
        return False
    at, name, quote = turns[n - 1 if q and n else n]["ts"], session.path.name, flat(quote, rules.QUOTE_MAX)
    if store.check_write(quote):            # 气头上贴了一段带密钥的：次数照记，原话不存
        quote = ""
    old = store.db.execute("SELECT * FROM rule_breaks WHERE rule_id = ? AND session = ? AND at = ?", (r["id"], name, at)).fetchone()
    if old is None:
        _record(store, clock, r["id"], "user", session=name, at=at, quote=quote)
    elif old["by"] == "code" and quote and not old["quote"]:
        with store.db:
            store.db.execute("UPDATE rule_breaks SET quote = ? WHERE id = ?", (quote, old["id"]))
    return old is None


def counts(store) -> dict[int, dict]:
    """规则 → {code, user, open, last, what, quote}：记下以后又犯了几次，open 是还没拿去商量的，后三个说最近那一次。"""
    return {r["rule_id"]: dict(r) for r in store.db.execute(
        "SELECT rule_id, SUM(by = 'code') AS code, SUM(by = 'user') AS user, SUM(settled = 0) AS open, MAX(ts) AS last, what, quote "       # SQLite：what 和 quote 取 MAX(ts) 那一行的
        "FROM rule_breaks GROUP BY rule_id")}


def tally(r: dict, c: dict | None) -> str:
    """给人看的一句。代码查不了的那些，没人指出不等于真没犯，不能说“没再犯”。"""
    if not c:
        return "记下以后没再犯" if checks(r["text"]) or r["words"] else "还没听你说又犯过"
    parts = [f"{who} {c[k]} 次" for k, who in (("code", "代码查出"), ("user", "你指出")) if c[k]]
    return f"记下以后又犯了 {c['code'] + c['user']} 次（{'，'.join(parts)}）"


# ---------------- 下次提醒 ----------------
def nudge(store, clock, said: str) -> str:
    """跟在用户这句话后面的提醒：上次没做到的规则、正在商量换说法的那条。没有就是空串。"""
    left, rows, out = store.kv_get(NUDGE) or {}, {str(r["id"]): r for r in rules.current(store)}, []
    now = [k for k in left if k in rows and fits(rows[k]["occasion"], said)]
    if left:
        store.kv_set(NUDGE, {k: n for k, v in left.items() if k in rows and (n := v - (k in now)) > 0})
    if now:
        out.append('<rule_reminder hint="用户定过、你最近没做到的规矩，这次用得上就照做，不用提起">\n'
                   + "\n".join(f"- [{k}] {rules.label(rows[k]['occasion'])}：{rows[k]['text']}" for k in now) + "\n</rule_reminder>")
    talk = store.kv_get(TALK) or {}
    if talk.get("left") and talking(store, clock, talk["id"]):
        store.kv_set(TALK, {**talk, "left": talk["left"] - 1})
        out.append(f"<rule_rewording>用户点了“换说法”，要改的是规则 [{talk['id']}]「{rows[str(talk['id'])]['text']}」。这句话要是在说新说法，"
                   f"就用 rule_add 记，replaces={talk['id']}；在说别的事就不用管。</rule_rewording>")
    return "\n".join(out)


def talking(store, clock, rule_id) -> bool:
    """是不是正在和用户商量这条规则：这时说“换成……”就是长期的，不用再说“以后”。"""
    t = store.kv_get(TALK) or {}
    return t.get("id") == rule_id and clock.time() - t["at"] < TALK_FOR and any(r["id"] == rule_id for r in rules.current(store))


# ---------------- 犯满三次，晚间消息里商量 ----------------
def evening(store, clock) -> Section | None:
    """一晚最多商量一条，犯得最多的先来。真的发出去才算问过：不回也不追问，再犯满三次才会再提。"""
    n = counts(store)
    r = max((r for r in rules.current(store) if n.get(r["id"], {}).get("open", 0) >= STRIKES), key=lambda r: n[r["id"]]["open"], default=None)
    if r is None:
        return None

    def asked():
        with store.db:
            store.db.execute("UPDATE rule_breaks SET settled = 1 WHERE rule_id = ?", (r["id"],))
        store.kv_set(TALK, {"id": r["id"], "at": clock.time(), "left": 0})
    text = (f"**📏 有条规则老没守住**\n「{rules.describe(r)}」{tally(r, n[r['id']])}。换个说法、留着，还是不要了？"
            f"直接回我就行，不要了也可以发 `/规则 停用 {r['id']}`。")
    press = lambda label, action, style="default": button(label, style, kind="rule_talk", action=action, rule_id=r["id"])
    return Section(text, [row(press("换说法", "reword"), press("留着", "keep"), press("不要了", "stop"))], sent=asked)


def on_talk(gw, value: dict) -> dict:
    store, act = gw.memory.store, value.get("action")
    try:
        r = rules.get(store, value.get("rule_id"))
        if act == "stop":
            return {"text": f"好，不要了：{rules.turn_off(store, gw.clock, r['id'])['text']}"}
        if r["valid_to"] is not None:
            return {"text": "这条规则已经停用了。", "tell": True}
        if act == "keep":
            return {"text": f"好，留着：{r['text']}"}
        store.kv_set(TALK, {"id": r["id"], "at": gw.clock.time(), "left": 3})
        return {"text": f"「{r['text']}」想改成什么样，直接告诉我。", "tell": True}
    except ToolError as e:
        return {"text": str(e), "tell": True}


# ---------------- 没说“以后”的纠正 ----------------
ASKS = """
再看一件事：<new_messages> 里，用户有没有纠正助手的说话方式或做事方式（“太长了”“先给结论”“别动不动就列表”）。
- 每条写 text（一句以后能照做的话）、occasion（只能是：{occasions}）、quote（用户原话，原样摘抄）。
- <corrections> 是已经记下的。说的是同一件事，就只填 quote 和 same（它的编号），不写 text。r 开头的是规则，只在用户抱怨没照做时才填。
- 不算：纠正内容对错（“不对，应该是周五”）、让助手改某一份东西（“把这段改短”）、提产品功能的想法、记账归类。
JSON 里多写一个字段 asks：[{{"text": "...", "occasion": "...", "quote": "...", "same": null}}]，没有就写 []。"""


def _hint(r) -> dict:
    return {**dict(r), "seen": json.loads(r["seen"])}


def hints(store, clock) -> list[dict]:
    """最近提过的，旧的在前。"""
    rows = [_hint(r) for r in store.db.execute("SELECT * FROM rule_hints ORDER BY id")]
    return [h for h in rows if h["seen"] and h["seen"][-1]["ts"] > clock.time() - HINT_DAYS * 86400]


def _due(h: dict) -> bool:
    """两段不同的对话里都说过；或者话里就说了“以后”，只是当时没记成。"""
    return len({s["session"] for s in h["seen"]}) >= 2 or any(s.get("lasting") for s in h["seen"])


class Watch:
    """挂在 MemoryManager.watchers 上：抽取事实的那次模型调用顺便认纠正。评测和离线脚本不挂，提示词和以前一模一样。"""

    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def prompt(self) -> tuple[str, str]:
        """（接在抽取提示词后面的说明，和新消息一起给的已记下的纠正）。"""
        kinds = "、".join(o.label for o in rules.OCCASIONS.values() if o.chat)
        known = [f"r{r['id']}: {r['text']}" for r in rules.current(self.store) if not r["words"]]
        known += [f"h{h['id']}: {h['text']}" for h in hints(self.store, self.clock)[-KNOWN_HINTS:] if h["state"] != "yes"]
        return ASKS.format(occasions=kinds), "\n\n<corrections>\n" + ("\n".join(known) or "（无）") + "\n</corrections>"

    def take(self, got: dict, session, said: list[str]):
        """模型认出来的逐条核对：原话对不上、场合不存在、含敏感内容的都丢掉。"""
        asks = got.get("asks")
        for a in [a for a in (asks if isinstance(asks, list) else []) if isinstance(a, dict)][:5]:
            quote = flat(a.get("quote"), rules.QUOTE_MAX)
            if len(squeeze(quote)) < 2 or not any(squeeze(quote) in squeeze(t) for t in said) or self.store.check_write(quote):
                continue
            same = re.fullmatch(r"([rh])(\d+)", str(a.get("same") or "").strip())
            kind, n = same.groups() if same else ("", "")
            try:
                if kind == "r":
                    pointed(self.store, self.clock, rules.get(self.store, n), quote, session)
                elif kind == "h":
                    self._again(int(n), quote, session, said)
                elif not self._recorded(quote, said):
                    draft = rules.check(self.store, text=a.get("text"), occasion=a.get("occasion"), quote=quote)
                    self._new(draft, session, said)
            except ToolError:
                continue

    def _recorded(self, quote: str, said: list[str]) -> bool:
        """对话里已经就这句话用 rule_add 记过（包括记了又被用户撤掉的）。"""
        here = [squeeze(t) for t in said if squeeze(quote) in squeeze(t)]
        return any(x in t for r in rules.every(self.store) if (x := squeeze(r["quote"])) for t in here)

    def _mark(self, quote, session, said) -> dict:
        return {"session": session.path.name, "quote": quote, "ts": self.clock.time(), "lasting": rules.lasting(quote, said)}

    def _new(self, draft: dict, session, said):
        with self.store.db:
            self.store.db.execute("INSERT INTO rule_hints(text, occasion, seen, created_at) VALUES(?,?,?,?)",
                                  (draft["text"], draft["occasion"], json.dumps([self._mark(draft["quote"], session, said)], ensure_ascii=False), self.clock.time()))

    def _again(self, hint_id: int, quote: str, session, said):
        h = next((h for h in hints(self.store, self.clock) if h["id"] == hint_id), None)
        if h and not any(squeeze(s["quote"]) == squeeze(quote) and s["session"] == session.path.name for s in h["seen"]):
            with self.store.db:
                self.store.db.execute("UPDATE rule_hints SET seen = ? WHERE id = ?",
                                      (json.dumps([*h["seen"], self._mark(quote, session, said)], ensure_ascii=False), hint_id))


def waiting(store, clock) -> list[dict]:
    """够两次、用户还没拿主意的：没问过的跟在下一条回复后面问，问过没答的留在记忆页上。"""
    return [h for h in hints(store, clock) if h["state"] in ("open", "asked") and h["occasion"] in rules.OCCASIONS and _due(h)]


def question(store, clock) -> tuple[dict, str] | None:
    """该问的一张卡片和它的文字版。每件事只主动问一次。"""
    h = next((h for h in reversed(waiting(store, clock)) if h["state"] == "open"), None)
    if h is None:
        return None
    with store.db:
        store.db.execute("UPDATE rule_hints SET state = 'asked' WHERE id = ?", (h["id"],))
    body = f"**{h['text']}**（适用：{rules.label(h['occasion'])}）\n你说过：" + "、".join(f"“{s['quote']}”" for s in h["seen"][-3:])
    press = lambda label, action, style="default": button(label, style, kind="rule_ask", action=action, hint_id=h["id"])
    return card("以后都这样吗？", body, press("以后都这样", "yes", "primary"), press("只是当时", "no")), f"{body}\n以后都这样的话，发 `/规则 记 {h['id']}`。"


def answer(store, clock, hint_id, yes: bool) -> tuple[str, dict | None]:
    """用户拿了主意。返回（给用户看的话，名额满了要发的卡片）。"""
    h = next((h for h in waiting(store, clock) if str(h["id"]) == str(hint_id)), None)
    if h is None:
        raise ToolError("这条已经处理过了。")
    last = h["seen"][-1]
    draft = rules.check(store, text=h["text"], occasion=h["occasion"], quote=last["quote"]) if yes else None
    with store.db:
        store.db.execute("UPDATE rule_hints SET state = ? WHERE id = ?", ("yes" if yes else "no", h["id"]))
    if not yes:
        return "好，只算当时那次。", None
    if draft["full"]:
        return f"「{rules.label(draft['occasion'])}」的规则满了，在卡片上选一条换掉。", rules.full_card(store, draft)
    return f"记住了：{rules.describe(rules.add(store, clock, draft, session=last['session']))}。", None


def on_ask(gw, value: dict) -> dict:
    try:
        text, more = answer(gw.memory.store, gw.clock, value.get("hint_id"), value.get("action") == "yes")
    except ToolError as e:
        return {"text": str(e), "tell": True}
    if more:
        gw.spawn(gw._show_card(more, text, channel=value.get("channel")), name="rule-card")
    return {"text": text}
