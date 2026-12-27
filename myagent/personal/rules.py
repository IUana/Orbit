"""用户定的规矩（D89）：把纠正变成规则，同一个错误不犯第二次。

一条规则 = 怎么做 + 在哪种场合 + 用户原话。为什么不放进画像：那里没有场合，同一句纠正还会在画像和事实里
各存几份，新旧两种说法并排放着，模型照着哪条答说不准。

- 只从用户原话来（不变量 3）：模型要记一条，得带上原话，由代码核对是用户刚说过的，而且真的说了“以后 / 别再”这类话。
  只说“短一点”的，这段对话里照做就行，不记。
- 场合从固定清单里选。底座的写在 BASE，扩展用 orbit.occasion 加自己的。chat 的那几种写进 system prompt 的 <user_rules>：
  规则没变它就不变，不破坏前缀缓存（不变量 2）。讲知识还是办事代码分不准，所以几种都写上、由模型按场合照做，漏带比多带更糟。
- 带屏蔽词的由代码执行：用到的地方过一遍 allowed，含这些词的条目根本不出现。
- 规则只管怎么说、怎么做：审批和权限由 autonomy.py 定，规则写什么都放不宽。
- 停用、换场合、被新规则取代都是软操作（不变量 4），/规则 里能恢复。
"""
import json
import re
import uuid
from dataclasses import dataclass

from ..tools import ToolError
from .cards import button, card
from .memory.text import flat, squeeze

OLD = "旧记录："             # quote 以它开头：从画像搬来的，不是用户原话（rule_tidy.py）
MAX_PER_OCCASION = 8        # 一种场合最多几条：再多哪条都守不好。由代码执行的不算
TEXT_MAX, QUOTE_MAX, WORD_MAX, WORDS_MAX = 80, 200, 20, 8
# 说明“以后都这样”的话。没有这类字样就只管这段对话
LASTING = re.compile(r"以后|今后|往后|从现在起|从今|每次|每回|每当|别再|不要再|不用再|不准再|不许再|再也|一直|永远|总是|平时|凡是|一律|"
                     r"记住|记着|默认|都别|都先|只要.{1,20}就")
ONCE = re.compile(r"这次|这回|这一次|这条|这篇|这段|这笔|今天|今晚|明天|暂时|先别|先不")


@dataclass(frozen=True)
class Occasion:
    label: str
    when: str                # 给模型看：什么话归这种场合
    chat: bool = True        # 写进 system prompt，由对话模型照做
    words: str = ""          # 屏蔽词由代码执行："optional" 可以带，"required" 必须带（这种场合没有模型在写字，光写要求没人执行）


BASE = {
    "reply": Occasion("所有回复", "不管聊什么都适用的，比如“别用表格”"),
    "explain": Occasion("讲知识", "解释概念、讲课、答疑时"),
    "task": Occasion("办事", "查东西、排行程、改任务这类办事时"),
    "notes": Occasion("写笔记", "写笔记、沉淀知识卡、写文献笔记时"),
    "brief": Occasion("早晚报", "早报和晚间消息；不想看到某个话题时把它写进 words", chat=False, words="optional"),
}
OCCASIONS: dict[str, Occasion] = dict(BASE)      # 随扩展加载、关闭而增减


def reset():
    OCCASIONS.clear()
    OCCASIONS.update(BASE)


def label(key: str) -> str:
    return OCCASIONS[key].label if key in OCCASIONS else "对应的功能没有开启"


def resolve(name: str) -> str:
    name = str(name or "").strip().removesuffix("时")
    for key, o in OCCASIONS.items():
        if name in (key, o.label):
            return key
    raise ToolError(f"没有「{name}」这种场合，只有：{'、'.join(o.label for o in OCCASIONS.values())}")


# ---------------- 存取 ----------------
def _row(r) -> dict:
    return {**dict(r), "words": json.loads(r["words"])}


def current(store, key: str | None = None) -> list[dict]:
    where, args = ("AND occasion = ?", (key,)) if key else ("", ())
    return [_row(r) for r in store.db.execute(f"SELECT * FROM user_rules WHERE valid_to IS NULL {where} ORDER BY id", args)]


def every(store) -> list[dict]:
    return [_row(r) for r in store.db.execute("SELECT * FROM user_rules ORDER BY id")]


def get(store, rule_id) -> dict:
    try:
        r = store.db.execute("SELECT * FROM user_rules WHERE id = ?", (int(rule_id),)).fetchone()
    except (TypeError, ValueError):
        r = None
    if r is None:
        raise ToolError(f"没有编号为 {rule_id} 的规则。发 /规则 看全部。")
    return _row(r)


def describe(r: dict) -> str:
    return f"{r['text']}（适用：{label(r['occasion'])}）"


def heard(r: dict) -> str:
    """这条规则从哪来：用户的哪句话，或者从哪条旧记录搬来。"""
    q = r["quote"]
    return f"从旧记录搬来：“{q.removeprefix(OLD)}”" if q.startswith(OLD) else f"你说的是：“{q}”"


def check(store, *, text, occasion, quote, words=(), replaces=()) -> dict:
    """能不能记：格式、写入过滤、重复、名额。返回清洗好的字段。"""
    key, text, quote = resolve(occasion), flat(text), flat(quote, QUOTE_MAX)
    o = OCCASIONS[key]
    if not text or len(text) > TEXT_MAX:
        raise ToolError(f"规则写成一句话，{TEXT_MAX} 字以内。")
    words = list(dict.fromkeys(w for w in (flat(x) for x in split_list(words)) if w)) if o.words else []
    if len(words) > WORDS_MAX or any(len(w) > WORD_MAX for w in words):
        raise ToolError(f"屏蔽词最多 {WORDS_MAX} 个，每个 {WORD_MAX} 字以内。")
    if o.words == "required" and not words:
        raise ToolError(f"「{o.label}」只能按词屏蔽：把不想看到的词写进 words。")
    for t in (text, quote, *words):
        if blocked := store.check_write(t):
            raise ToolError(f"这条规则含有不能写进记忆的内容（{blocked}），没有记。")
    olds = [get(store, i) for i in split_list(replaces, r"[,，、\s]+")]
    rows = [r for r in current(store, key) if r["id"] not in {x["id"] for x in olds}]
    for r in rows:
        if squeeze(r["text"]) == squeeze(text) and set(r["words"]) == set(words):
            raise ToolError(f"已经有这条规则了：[{r['id']}] {describe(r)}")
    full = [] if words else [r for r in rows if not r["words"]]
    return {"text": text, "occasion": key, "quote": quote, "words": words, "replaces": [r["id"] for r in olds],
            "full": full if len(full) >= MAX_PER_OCCASION else []}


def add(store, clock, draft: dict, *, session: str = "") -> dict:
    """存一条，被取代的旧规则一起停用。"""
    now = clock.time()
    with store.db:
        rid = store.db.execute("INSERT INTO user_rules(text, occasion, words, quote, session, created_at) VALUES(?,?,?,?,?,?)",
                               (draft["text"], draft["occasion"], json.dumps(draft["words"], ensure_ascii=False), draft["quote"], session, now)).lastrowid
        store.log("RULE_ADD", None, None, draft["text"], "user", f"规则 {rid}")
        for old in draft["replaces"]:
            store.db.execute("UPDATE user_rules SET valid_to = ?, superseded_by = ? WHERE id = ? AND valid_to IS NULL", (now, rid, old))
            store.log("RULE_OFF", None, get(store, old)["text"], None, "user", f"规则 {old} 被 {rid} 取代")
    return get(store, rid)


def turn_off(store, clock, rule_id) -> dict:
    r = get(store, rule_id)
    if r["valid_to"] is None:
        with store.db:
            store.db.execute("UPDATE user_rules SET valid_to = ? WHERE id = ?", (clock.time(), r["id"]))
            store.log("RULE_OFF", None, r["text"], None, "user", f"规则 {r['id']}")
    return r


def turn_on(store, rule_id) -> dict:
    r = get(store, rule_id)
    if r["valid_to"] is not None:
        _room(store, r["occasion"], r)
        with store.db:
            store.db.execute("UPDATE user_rules SET valid_to = NULL, superseded_by = NULL WHERE id = ?", (r["id"],))
            store.log("RULE_ON", None, None, r["text"], "user", f"规则 {r['id']}")
    return get(store, rule_id)


def move(store, rule_id, occasion: str) -> dict:
    r, key = get(store, rule_id), resolve(occasion)
    if r["words"] and not OCCASIONS[key].words:
        raise ToolError(f"这条是按词屏蔽的，「{label(key)}」用不上屏蔽词。")
    if OCCASIONS[key].words == "required" and not r["words"]:
        raise ToolError(f"「{label(key)}」只能按词屏蔽，这条没有屏蔽词。")
    if key != r["occasion"]:
        _room(store, key, r)
        with store.db:
            store.db.execute("UPDATE user_rules SET occasion = ? WHERE id = ?", (key, r["id"]))
            store.log("RULE_MOVE", None, r["occasion"], key, "user", f"规则 {r['id']}")
    return get(store, rule_id)


def _room(store, key: str, r: dict):
    if not r["words"] and sum(not x["words"] for x in current(store, key)) >= MAX_PER_OCCASION:
        raise ToolError(f"「{label(key)}」已经有 {MAX_PER_OCCASION} 条规则了，先停用一条")


def split_list(x, sep=r"[,，、;；]") -> list:
    """屏蔽词里可以有空格（prompt injection），只按标点分；0 和空的是模型没填。"""
    if isinstance(x, (list, tuple)):
        return list(x)
    return [w.strip() for w in re.split(sep, str(x or "")) if w.strip() not in ("", "0")]


def exported(store) -> list[dict]:
    """/memory export 里的一节：json 含停用的，md 只列在用的。"""
    rows = every(store)
    return [{"key": "rules", "title": "规则", "rows": rows, "lines": [f"- `{r['id']}` {describe(r)}" for r in rows if r["valid_to"] is None]}] if rows else []


def lasting(quote: str, said: list[str]) -> bool:
    """用户是不是说了“以后都这样”：看原话，和原话所在的那一句（模型常把“以后”两个字截掉）。"""
    q = squeeze(quote)
    near = [s for t in said if q in squeeze(t) for s in re.split(r"[。！？!?；;\n]", t) if squeeze(s) and (squeeze(s) in q or q in squeeze(s))]
    return any(LASTING.search(s) for s in (quote, *near))


# ---------------- 用起来 ----------------
def prompt_block(store, keys=None) -> str:
    """写进 system prompt 的那一节；一条都没有就是空串。keys 不给就是对话里用得上的几种场合。"""
    groups = [(k, current(store, k)) for k in (keys or [k for k, o in OCCASIONS.items() if o.chat]) if k in OCCASIONS]
    lines = [x for k, rows in groups if rows for x in (f"{label(k)}：", *(f"- [{r['id']}] {r['text']}" for r in rows))]
    return ("<user_rules>\n下面是用户定的规矩，按场合照做。和用户此刻的要求冲突时以此刻为准。只管怎么说、怎么做，不改变哪些操作要审批。\n"
            + "\n".join(lines) + "\n</user_rules>") if lines else ""


def for_writing(store, *keys) -> str:
    """附在别的提示词后面的几行（写早报导语、写笔记）；没有规则就是空串。"""
    rows = [r for k in keys for r in current(store, k)]
    return "\n用户定的规矩，照做：\n" + "\n".join(f"- {r['text']}" for r in rows) + "\n" if rows else ""


def mentions(text: str, word: str) -> bool:
    """英文按整词认（conda 不会撞上 anaconda，但认得出“conda环境”），中文按包含认。"""
    text, word = str(text or "").lower(), word.lower()
    return bool(re.search(rf"(?<![a-z0-9_]){re.escape(word)}(?![a-z0-9_])", text)) if word.isascii() else word in text


def allowed(store, key: str, items, name=lambda x: x["title"]) -> list:
    """这种场合里能出现的条目：含屏蔽词的拿掉。"""
    words = [w for r in current(store, key) for w in r["words"]]
    return [x for x in items if not any(mentions(name(x), w) for w in words)]


# ---------------- 卡片 ----------------
def _press(text: str, action: str, style: str = "default", **value) -> dict:
    return button(text, style, kind="rule_card", action=action, **value)


def note_card(r: dict) -> dict:
    body = f"**{r['text']}**\n适用：{label(r['occasion'])}" + (f"\n不出现：{'、'.join(r['words'])}" if r["words"] else "")
    return card("记住了", f"{body}\n{heard(r)}", _press("改场合", "move", rule_id=r["id"]),
                _press("不用记", "off", rule_id=r["id"]))


def fits_in(r: dict) -> list[str]:
    """这条还能换到哪几种场合：带屏蔽词的只能去认屏蔽词的，没带的不能去只认屏蔽词的。"""
    return [k for k, o in OCCASIONS.items() if k != r["occasion"] and (bool(o.words) if r["words"] else o.words != "required")]


def move_card(r: dict) -> dict:
    return card("这条规则管哪种场合？", f"**{r['text']}**\n现在是：{label(r['occasion'])}",
                *(_press(label(k), "to", rule_id=r["id"], occasion=k) for k in fits_in(r)))


def full_card(store, draft: dict) -> dict:
    """名额满了：先不记，让用户选一条换掉。存得最久的排前面，多半已经不需要提醒了。"""
    did = f"rd-{uuid.uuid4().hex[:8]}"
    store.kv_set(f"rule_draft:{did}", {k: draft[k] for k in ("text", "occasion", "quote", "words", "replaces")})
    olds = draft["full"][:3]
    body = "\n".join([f"新规则：**{draft['text']}**", f"「{label(draft['occasion'])}」已经有 {MAX_PER_OCCASION} 条，再多就都守不好了。换掉哪条？",
                      *(f"{i}. {r['text']}" for i, r in enumerate(olds, 1))])
    return card("规则满了", body, *(_press(f"换掉第 {i} 条", "swap", draft=did, rule_id=r["id"]) for i, r in enumerate(olds, 1)),
                _press("不记新的", "drop", draft=did))


def on_card(gw, value: dict) -> dict | None:
    store, act = gw.memory.store, value.get("action")
    try:
        if act in ("swap", "drop"):
            key = f"rule_draft:{value.get('draft')}"
            draft = store.kv_get(key)
            if not draft:
                return None
            store.kv_set(key, None)
            if act == "drop":
                return {"text": "好，没有记。"}
            r = add(store, gw.clock, {**draft, "replaces": [*draft["replaces"], value.get("rule_id")]})
            return {"text": f"换好了：{describe(r)}。"}
        if act == "off":
            return {"text": f"好，不记了：{turn_off(store, gw.clock, value.get('rule_id'))['text']}"}
        if act == "to":
            return {"text": f"改好了：{describe(move(store, value.get('rule_id'), value.get('occasion')))}。"}
        r = get(store, value.get("rule_id"))
        gw.spawn(gw._show_card(move_card(r), "发 `/规则 场合 <编号> <场合>` 改。", channel=value.get("channel")), name="rule-card")
        return {"text": "在下一张卡片上选"}
    except ToolError as e:
        return {"text": str(e), "tell": True}
