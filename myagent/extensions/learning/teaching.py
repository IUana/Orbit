"""哪种讲法对哪个知识点有用（D96）：只记用户亲口说的，绑在知识点上，不推广成“视觉型学习者”这类标签。

- 管用：用户点出了是什么起的作用（“这个例子好懂”）才记，光说“懂了”不记，那多半是客气或收尾；
- 没用：说没懂就记，刚才用的是哪种讲法由模型填，页面上写明这不是用户说的。
这不是掌握度证据，不动等级和半衰期。同一种讲法在 PROMOTE 个知识点上管用，问一次要不要变成规则（D89），点了才算。
"""
import re
from datetime import datetime

from ...personal import rules
from ...personal.cards import button, card
from ...personal.ext import Action, ToolError, params
from ...personal.memory.text import check_verbatim, flat, squeeze

SCHEMA = """
CREATE TABLE IF NOT EXISTS teaching_notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, spot_id TEXT NOT NULL, way TEXT NOT NULL, helped INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT '',
  quote TEXT NOT NULL, session TEXT NOT NULL DEFAULT '', at INTEGER, created_at REAL NOT NULL, removed_at REAL
)"""
# 讲法：叫法、用户会怎么提到它。清单固定才数得出“同一种讲法在几个知识点上管用”
WAYS = {
    "example": ("举例子", r"例子|举例|实例|案例|场景"),
    "analogy": ("打比方", r"比方|比喻|类比|好比|想象成"),
    "picture": ("画图", r"图|画"),
    "steps": ("一步步拆开", r"一步|步骤|逐步|分步|拆开|拆解|流程"),
    "derive": ("推公式", r"推导|公式|证明|推一遍"),
    "numbers": ("代入数字算一遍", r"数字|算一遍|算了一遍|代入|具体的数"),
    "code": ("看代码", r"代码|伪码|跑一遍|程序"),
    "compare": ("和相近的对比", r"对比|比较|放在一起|区别"),
    "plain": ("先说大白话", r"直觉|人话|通俗|大白话|白话|一句话"),
}
NAMES = {**{k: k for k in WAYS}, **{label: k for k, (label, _) in WAYS.items()}}
THIS_WAY = re.compile(r"讲法|说法|(?:这么|这样|这)(?:一)?(?:讲|解释)|这么一说")          # 指着刚才那种讲法说的，没说名字
GOT = re.compile(r"懂|明白|清楚|理解|管用|有用|直观|清晰|开窍|get", re.I)
LOST = re.compile(r"(?:没|不|没有)(?:太|大|怎么|完全|能|是很|很)?(?:听|看|读|弄|搞|想)?(?:太|得)?(?:懂|明白|理解|清楚|直观)|(?:听|看|弄|搞|想)不(?:太)?(?:懂|明白|清楚)|"
                  r"糊涂|迷糊|绕晕|太绕|晕了|更乱|云里雾里|一头雾水|太抽象|没用|帮助不大|get不到", re.I)
PROMOTE = 3                         # 在几个知识点上管用，才问要不要推广
ASKED = "teaching_asked"            # 问过要不要推广的讲法，每种只问一次
DETAIL_MAX, QUOTE_MAX, SHOW = 60, 120, 2
USAGE = "用法：/讲法 看全部 · /讲法 删 <编号> · /讲法 恢复 <编号>"


def ensure(store) -> None:
    store.db.execute(SCHEMA)


def label(way: str) -> str:
    return WAYS[way][0]


# ---------------- 核对 ----------------
def _clauses(quote: str, said: str) -> list[str]:
    """摘的这段所在的小句：“没听懂”摘成“听懂”意思就反了，要连着小句一起看。"""
    q = squeeze(quote)
    return [quote, *(s for s in re.split(r"[。！？!?；;，,\n]", said) if q and q in squeeze(s))]


def check(way: str, outcome: str, quote: str, said: str) -> tuple[str, bool]:
    """能不能记：是不是用户这句话里的原话，有没有说懂没懂，管用的有没有点出是什么起的作用。返回（讲法，管用没有）。"""
    key = NAMES.get(str(way or "").strip())
    if key is None:
        raise ToolError("way 只能是：" + "、".join(f"{k}（{v[0]}）" for k, v in WAYS.items()))
    if outcome not in ("helped", "not_helped"):
        raise ToolError("outcome 只能是 helped 或 not_helped。")
    if not flat(quote) or check_verbatim({"quote": [quote]}, [said]):
        raise ToolError("quote 要照抄用户刚才这句话里的原话。他没说懂没懂就不用记。")
    near = _clauses(quote, said)
    lost = any(LOST.search(s) for s in near)
    if outcome == "not_helped":
        if not lost:
            raise ToolError("这句话没说没懂，不记。照常回答就行。")
        return key, False
    if lost or not any(GOT.search(s) for s in near):
        raise ToolError("这句话没说这样讲管用，不记。照常回答就行。")
    named = [k for k, (_, words) in WAYS.items() if any(re.search(words, s) for s in near)]
    if named and key not in named:
        raise ToolError(f"用户说的是{'、'.join(label(k) for k in named)}，way 填错了。")
    if not named and not any(THIS_WAY.search(s) for s in near):
        raise ToolError("用户只说懂了，没说是什么起的作用，不记。照常回答就行，也不要追问。")
    return key, True


# ---------------- 存取 ----------------
def _rows(store, where: str = "1", args: tuple = ()) -> list[dict]:
    ensure(store)
    return [dict(r) for r in store.db.execute("SELECT n.*, s.title FROM teaching_notes n JOIN spots s ON s.id = n.spot_id"
                                              f" WHERE {where} ORDER BY n.created_at DESC, n.id DESC", args)]


def add(store, clock, *, spot_id: str, way: str, helped: bool, quote: str, detail: str = "", session: str = "", at: int | None = None) -> dict:
    quote, detail = flat(quote, QUOTE_MAX), flat(detail, DETAIL_MAX)
    if store.check_write(quote):
        raise ToolError("这句话里有不能写进记忆的内容，没有记。")
    detail = "" if store.check_write(detail) else detail
    ensure(store)
    same = next((r for r in of_spot(store, spot_id) if r["way"] == way and bool(r["helped"]) == helped and squeeze(r["quote"]) == squeeze(quote)), None)
    if same:
        return same
    with store.db:
        nid = store.db.execute("INSERT INTO teaching_notes(spot_id, way, helped, detail, quote, session, at, created_at) VALUES(?,?,?,?,?,?,?,?)",
                               (spot_id, way, int(helped), detail, quote, session, at, clock.time())).lastrowid
    return _rows(store, "n.id = ?", (nid,))[0]


def of_spot(store, spot_id: str, *, unlisted=lambda session: []) -> list[dict]:
    """这个知识点上还算数的，新的在前。原话已经被用户彻底删除的不再拿出来（D90）。"""
    return _listed(_rows(store, "n.spot_id = ? AND n.removed_at IS NULL", (spot_id,)), unlisted)


def _listed(rows: list[dict], unlisted) -> list[dict]:
    spans = {s: unlisted(s) for s in {r["session"] for r in rows if r["session"]}}
    return [r for r in rows if r["at"] is None or not any(a <= r["at"] < b for a, b in spans.get(r["session"], []))]


def latest(rows: list[dict]) -> list[dict]:
    """同一种讲法说过几次，以最近一次为准。rows 要新的在前。"""
    return list({r["way"]: r for r in reversed(rows)}.values())[::-1]


def update(store, clock, note_id, action: str) -> str:
    ref = str(note_id).lstrip("#")
    rows = _rows(store, "n.id = ?", (int(ref),)) if ref.isdigit() else []
    if not rows or action not in ("remove", "restore"):
        raise ToolError(f"没有第 {note_id} 条讲法记录。{USAGE}")
    with store.db:
        store.db.execute("UPDATE teaching_notes SET removed_at = ? WHERE id = ?", (clock.time() if action == "remove" else None, int(ref)))
    what = f"第 {ref} 条（{rows[0]['title']}，{label(rows[0]['way'])}）"
    return f"删掉了{what}，以后讲它时不再参考。要找回来：/讲法 恢复 {ref}" if action == "remove" else f"恢复了{what}。"


# ---------------- 用起来 ----------------
def for_recall(store, spot_id: str, unlisted) -> list[str]:
    """跟着知识点一起带给模型的几行。因为上次没懂而换讲法时说半句，照管用的讲时不提。"""
    rows = latest(of_spot(store, spot_id, unlisted=unlisted))
    how = lambda r: f"「{label(r['way'])}」" + (f"（{r['detail']}）" if r["detail"] else "") + f"，用户说“{r['quote']}”"
    good, bad = [r for r in rows if r["helped"]][:SHOW], [r for r in rows if not r["helped"]][:SHOW]
    return ([f"  - 讲它时先用这种讲法：{how(r)}——直接用，不用提" for r in good]
            + [f"  - 讲它时避开这种讲法：{how(r)}——换一种，开头带半句说明上次那样讲没懂、这次换了什么" for r in bad])


def page_items(store, spot_id: str, unlisted) -> list[dict]:
    return [{"id": r["id"], "way": label(r["way"]), "helped": bool(r["helped"]), "detail": r["detail"], "quote": r["quote"], "ts": r["created_at"]}
            for r in of_spot(store, spot_id, unlisted=unlisted)]


def show(store, clock, unlisted) -> str:
    rows = _listed(_rows(store, "n.removed_at IS NULL"), unlisted)
    if not rows:
        return "还没有讲法记录。听我讲东西时说一句“这个例子好懂”或者“没听懂”，会记在那个知识点上。"
    day = lambda ts: datetime.fromtimestamp(ts, clock.now().tzinfo).strftime("%m-%d")
    return "\n".join(["哪种讲法对你有用：", *(f"- #{r['id']}「{r['title']}」{label(r['way'])}{'管用' if r['helped'] else '没懂'}"
                                          + (f"（{r['detail']}）" if r["detail"] else "") + f"，{day(r['created_at'])} 你说“{r['quote']}”" for r in rows), USAGE])


# ---------------- 推广成规则：只问一次，用户点了才算 ----------------
def promote(store, way: str, unlisted) -> tuple[dict, str] | None:
    """这种讲法已经在 PROMOTE 个知识点上管用（每个以最近一次为准）→ 一张问用户的卡片。"""
    asked = store.kv_get(ASKED, []) or []
    rows = _listed(_rows(store, "n.way = ? AND n.removed_at IS NULL", (way,)), unlisted)
    by_spot = {r["spot_id"]: r for r in reversed(rows)}
    good = [r for r in by_spot.values() if r["helped"]]
    if way in asked or len(good) < PROMOTE:
        return None
    store.kv_set(ASKED, [*asked, way])
    if any(re.search(WAYS[way][1], r["text"]) for r in rules.current(store, "explain")):      # 用户已经定过这样的规则
        return None
    body = "\n".join([f"这 {len(good)} 个知识点你都说「{label(way)}」管用：", *(f"- {r['title']}：“{r['quote']}”" for r in good[-4:]),
                      "以后讲别的知识也先这样讲？不点就只留在这几个知识点上。"])
    press = lambda text, action, style="default": button(text, style, kind="teaching_rule", action=action, way=way)
    return (card("以后都这样讲吗？", body, press("以后都先这样讲", "yes", "primary"), press("不用", "no")),
            f"{body}\n要的话说一句“以后讲知识先{label(way)}”。")


def rule_from(store, clock, way: str) -> tuple[str, dict | None]:
    """用户点了“以后都先这样讲” → 一条讲知识时的规则。返回（给用户看的话，名额满了要发的卡片）。"""
    last = next((r for r in _rows(store, "n.way = ? AND n.helped = 1 AND n.removed_at IS NULL", (way,))), None)
    if way not in WAYS or last is None:
        raise ToolError("这几条讲法记录已经不在了，没有记。")
    draft = rules.check(store, text=f"讲知识时先{label(way)}，再讲别的", occasion="explain", quote=last["quote"])
    if draft["full"]:
        return f"「{rules.label('explain')}」的规则满了，在卡片上选一条换掉。", rules.full_card(store, draft)
    return f"记住了：{rules.describe(rules.add(store, clock, draft, session=last['session']))}。", None


# ---------------- 操作 ----------------
def _parse(arg: str) -> dict | None:
    w = arg.split()
    verbs = {"删": "remove", "删除": "remove", "rm": "remove", "恢复": "restore", "restore": "restore"}
    return {"note_id": w[1], "action": verbs[w[0]]} if len(w) == 2 and w[0] in verbs else None


def make_actions(store, clock, *, unlisted, note, guard) -> list[Action]:
    return [
        Action("teach_note", "记下哪种讲法对用户有用，绑在知识点上，下次讲它时参考。只在两种情况下调："
               "① 你刚讲完一个知识点，用户说没懂、听不懂、更糊涂了 → outcome=not_helped，way 填你刚才用的讲法，记完马上换一种重讲；"
               "② 用户点出了是什么让他懂的（“这个例子好懂”“画成图就清楚了”）→ outcome=helped。"
               "用户只说“懂了”“明白了”“谢谢”时不要调，也不要追问是什么起的作用；第一次来问、说自己不懂某个概念，不是没听懂你讲的，也不要调。"
               "用户说“以后讲东西都……”是定规矩，用 rule_add。concept 是知识点的名字；quote 照抄用户刚才那句话里的原话；"
               "detail 用十几个字写具体怎么讲的（比如“把桶比作停车位”）。way 选一个：" + "、".join(f"{k} {v[0]}" for k, v in WAYS.items()) + "。",
               note, params(["concept", "way", "outcome", "quote"], concept="string", way={"type": "string", "enum": list(WAYS)},
                            outcome={"type": "string", "enum": ["helped", "not_helped"]}, quote="string", detail="string"),
               tool_guard=guard, auto=True),
        Action("teach_notes", "看记下的讲法：哪种讲法对用户的哪个知识点管用或没用，带编号和原话。", lambda: show(store, clock, unlisted), params([]),
               "/讲法", lambda arg: {} if not arg.strip() else None, read_only=True),
        Action("teach_update", "用户说某条讲法记错了、不用再参考时删掉（action=remove），或者恢复（restore）。note_id 先用 teach_notes 看。",
               lambda note_id, action: update(store, clock, note_id, action), params(["note_id", "action"], note_id="string", action="string"),
               "/讲法", _parse, auto=True),
    ]
