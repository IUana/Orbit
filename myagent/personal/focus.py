"""重点清单（D100 第 1 步）：用户最近在忙什么，分三档，早报、排序和定时任务都照它走。

为什么不继续用一整块文字：current_focus 是 1000 字的自由文本，写满之后新的进不来，过去的事也没人删；
而且代码读不出“这件先放着”，早报照样推。现在清单在表 focus_items 里，那一块由 render 生成，只读。

- 用户说出口的当场改，回复后跟一张能撤回的卡片；日期到了、好多天没提这种猜的，放在晚间消息里问，一晚最多一件。
- 哪个任务、路径、目标是为哪一件服务的，由后台标在 kv（follow.py）；没标的按名字认。
- 改动记在 focus_log：动过的行原来什么样，撤回时照着放回去。
"""
import json
import re
from datetime import date, timedelta

from ..tools import ToolError
from .cards import button, card, row
from .dates import end_named
from .ext import Section
from .memory.text import flat, squeeze

LEVELS = {"main": "主线", "side": "同时在做", "parked": "先放着", "done": "做完了"}
LIVE = ("main", "side", "parked")
ROOM = {"main": 1, "side": 3, "parked": 8}
TEXT_MAX, QUOTE_MAX = 40, 200
QUIET = {"main": 7, "side": 14}             # 多少天没提就问一句还在不在做
ASK_AGAIN = 7                               # 问过没回答，过几天再问
EXTEND = {"main": 3, "side": 7}             # “再延几天”按钮延几天
BLOCK = "current_focus"
LINKS = "focus_links"                       # kv：{在跑的东西: 为哪一件（没有就 null）}
BEFORE = "focus_before"                     # kv：有清单之前那一块的原文
KEEP = object()
NO_END = re.compile(r"^(?:无|没有|不限|不定|不设|取消|去掉)|(?:没有?|不[设定限])\S{0,3}(?:期限|日期|时间)")
# 名字里太常见、认不出是哪件事的词
GENERIC = {"学习", "基础", "准备", "项目", "论文", "面试", "计划", "复习", "每天", "每日", "知识", "完成", "实现", "提醒", "任务", "课程", "开始", "研究", "方向", "整理"}


# ---------------- 存取 ----------------
def items(store, *levels) -> list[dict]:
    """主线在前，然后同时在做、先放着；不给档位就是这三档。"""
    want = levels or LIVE
    rows = [dict(r) for r in store.db.execute(f"SELECT * FROM focus_items WHERE level IN ({','.join('?' * len(want))}) ORDER BY id", want)]
    return sorted(rows, key=lambda x: list(LEVELS).index(x["level"]))


def get(store, item_id) -> dict:
    try:
        r = store.db.execute("SELECT * FROM focus_items WHERE id = ?", (int(item_id),)).fetchone()
    except (TypeError, ValueError):
        r = None
    if r is None:
        raise ToolError(f"清单里没有编号 {item_id}。发 /重点 看全部。")
    return dict(r)


def started(store) -> bool:
    """清单建过没有。没建过的时候，照旧读那一块原来的文字。"""
    return store.db.execute("SELECT 1 FROM focus_items LIMIT 1").fetchone() is not None


def old_text(store) -> str:
    """有清单之前写在那一块里的文字：还没建清单就是它现在的内容，建过了是收起来的那份。"""
    return (store.block(BLOCK) or {}).get("value", "").strip() if not started(store) else store.kv_get(BEFORE) or ""


def active_text(store) -> str:
    """论文、知识点排序用的“最近在忙什么”：先放着的不算。"""
    return "\n".join(x["text"] for x in items(store, "main", "side")) if started(store) else (store.block(BLOCK) or {}).get("value", "")


def _day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.month} 月 {d.day} 日"


def describe(x: dict) -> str:
    tail = "，".join([*([f"到 {_day(x['until'])}"] if x["until"] and x["level"] != "done" else []), *([f"接着做「{x['next']}」"] if x["next"] else [])])
    return x["text"] + (f"（{tail}）" if tail else "")


def render(store) -> str:
    """写进 system prompt 的那一块。只有日期、没有“还剩几天”：清单没变它就不变，不破坏前缀缓存（不变量 2）。"""
    out = []
    for x in items(store):
        when = "，".join([f"{x['since']} 起", *([f"到 {x['until']}"] if x["until"] else []), *([f"接着做：{x['next']}"] if x["next"] else [])])
        out.append(f"{LEVELS[x['level']]}：[{x['id']}] {x['text']}（{when}）")
    return "\n".join(out)


def _sync(store, actor: str):
    store.set_block(BLOCK, render(store), actor=actor, op="FOCUS")


def parse_until(text: str, today: date) -> str | None:
    """用户说的期限 → 日期；“不限”是 None。认不出就报错，不猜。"""
    text = flat(text)
    if NO_END.search(text):
        return None
    day = end_named(text, today)
    if day is None:
        raise ToolError(f"没认出「{text}」是哪天。写成“1 月 10 日”“下周五”“月底”“再延三天”这样，没有期限就写“不限”。")
    return day.isoformat()


# ---------------- 改 ----------------
def change(store, clock, *, item=0, text: str = "", level: str = "", until=KEEP, next_step: str | None = None, quote: str = "", session: str = "",
           by: str = "user", old_main: str = "") -> dict:
    """改一件，或者添一件。返回 {log, item, was（原来的档位，新添的是空）, until_was, moved: 被挤下来的主线}。
    换了主线，原来那件放到“同时在做”，放不下就先放着，已经到日子的算做完；old_main 可以指定去哪。"""
    now, today = clock.time(), clock.now().date().isoformat()
    text, quote = flat(text), flat(quote, QUOTE_MAX)
    live, first = items(store), not started(store)
    old = get(store, item) if item else next((x for x in items(store, *LEVELS) if text and squeeze(x["text"]) == squeeze(text)), None)
    if old is None and not text:
        raise ToolError("要写上是哪件事。")
    if len(text) > TEXT_MAX or len(flat(next_step)) > TEXT_MAX:
        raise ToolError(f"每件事写成一个短名字，{TEXT_MAX} 字以内。")
    level = level or (old["level"] if old else "side")
    if level not in LEVELS:
        raise ToolError(f"只有这几档：{'、'.join(LEVELS.values())}")
    for t in (text, quote, flat(next_step)):
        if t and (blocked := store.check_write(t)):
            raise ToolError(f"含有不能写进记忆的内容（{blocked}），没有改。")
    others = [x for x in live if old is None or x["id"] != old["id"]]
    count = lambda k: sum(x["level"] == k for x in others)
    moved = next((x for x in others if x["level"] == "main"), None) if level == "main" else None
    if level in ("side", "parked") and (old is None or old["level"] != level) and count(level) >= ROOM[level]:
        raise ToolError(f"「{LEVELS[level]}」已经有 {ROOM[level]} 件了（{'、'.join(x['text'] for x in others if x['level'] == level)}），先说哪件挪走。")

    new = {**(old or {"since": today, "until": None, "next": "", "quote": "", "session": "", "created_at": now}), "level": level, "updated_at": now,
           "seen_at": now, "asked_at": None, **({"text": text} if text else {}), **({"until": until} if until is not KEEP else {}),
           **({"next": flat(next_step)} if next_step is not None else {}), **({"quote": quote, "session": session} if quote else {})}
    if old and old["level"] != level:
        new["since"] = today
        if until is KEEP and level == "parked":
            new["until"] = None                 # 先放着的没有期限，不然过几天又来问“到日子了”
    if new["until"] and new["until"] < today and level != "done":
        if until is not KEEP:
            raise ToolError(f"{_day(new['until'])}已经过了，换一个日期。")
        if old["level"] != level:
            new["until"] = None                 # 过了期的重新拾起来：旧期限不算数了
    with store.db:
        before = {}
        if moved:
            before[moved["id"]] = moved
            to = old_main or ("done" if moved["until"] and moved["until"] <= today else "side" if count("side") < ROOM["side"] else "parked")
            _write(store, {**moved, "level": to, "since": today, "updated_at": now, "asked_at": None, **({"until": None} if to == "parked" else {})})
            moved = {**moved, "to": to}
        if old:
            before[old["id"]] = old
            _write(store, new)
        else:
            new["id"] = _write(store, new)
            before[new["id"]] = None
        if first and (was := (store.block(BLOCK) or {}).get("value", "").strip()):
            store.kv_set(BEFORE, was)           # 第一次有清单：以前写的那几行收起来，/重点 整理 能从里面挑
        log = store.db.execute("INSERT INTO focus_log(at, by, quote, item, before) VALUES(?,?,?,?,?)",
                               (now, by, quote, new["id"], json.dumps(before, ensure_ascii=False))).lastrowid
        _sync(store, by)
    return {"log": log, "item": get(store, new["id"]), "was": old["level"] if old else "", "until_was": old["until"] if old else None, "moved": moved}


def adopt(store, clock, rows, *, by: str = "user", clear: bool = False) -> dict:
    """一次放进几件：整理旧的近期重心、首启向导、/profile。放不下的往下一档挪，都满了就不要了；已经有的不重复放。
    rows：[{text, level, until?, next?, quote?}]。clear：先把现在的都收掉（/profile import --reset）。返回 {log, items, left}。"""
    now, today, before, added, left = clock.time(), clock.now().date().isoformat(), {}, [], []
    was = (store.block(BLOCK) or {}).get("value", "").strip() if not started(store) else ""
    with store.db:
        if clear:
            for x in items(store):
                before[x["id"]] = x
                _write(store, {**x, "level": "done", "updated_at": now})
        for r in rows:
            live = items(store)
            text, quote = flat(r["text"], TEXT_MAX), flat(r.get("quote"), QUOTE_MAX)
            if not text or store.check_write(f"{text} {quote}") or any(squeeze(x["text"]) == squeeze(text) for x in live):
                continue
            fits = [k for k in LIVE[LIVE.index(r["level"]):] if sum(x["level"] == k for x in live) < ROOM[k]]
            if not fits:
                left.append(text)
                continue
            until = r.get("until") if fits[0] != "parked" else None
            before[_write(store, {"text": text, "level": fits[0], "since": today, "until": until, "next": flat(r.get("next"), TEXT_MAX), "quote": quote,
                                  "session": "", "created_at": now, "updated_at": now, "seen_at": now, "asked_at": None})] = None
            added.append(text)
        if not before:
            raise ToolError("没有能放进清单的。" + (f"每一档都满了：{'、'.join(left)}。" if left else ""))
        if was:
            store.kv_set(BEFORE, "" if clear else was)
        log = store.db.execute("INSERT INTO focus_log(at, by, quote, item, before) VALUES(?,?,'',0,?)", (now, by, json.dumps(before, ensure_ascii=False))).lastrowid
        _sync(store, by)
    return {"log": log, "added": added, "left": left}


def take_lines(store, clock, lines, *, clear: bool = False) -> dict:
    """用户在向导、/profile 里一行一件写的：没有主线时第一件当主线，其余是同时在做。原句留作原话。"""
    first = clear or not items(store, "main")
    clean = [re.sub(r"^近期重心[:：]\s*|\s*[（(]\d{4}-\d{2}-\d{2}[)）]\s*$", "", t.strip()) for t in lines]
    return adopt(store, clock, [{"text": t, "quote": t, "level": "main" if first and i == 0 else "side"} for i, t in enumerate(clean) if t], clear=clear)


COLUMNS = ("text", "level", "since", "until", "next", "quote", "session", "created_at", "updated_at", "seen_at", "asked_at")


def _write(store, x: dict) -> int:
    values = [x[c] for c in COLUMNS]
    if "id" in x:
        store.db.execute(f"INSERT INTO focus_items(id, {', '.join(COLUMNS)}) VALUES(?{', ?' * len(COLUMNS)}) ON CONFLICT(id) DO UPDATE SET "
                         + ", ".join(f"{c} = excluded.{c}" for c in COLUMNS), [x["id"], *values])
        return x["id"]
    return store.db.execute(f"INSERT INTO focus_items({', '.join(COLUMNS)}) VALUES({', '.join('?' * len(COLUMNS))})", values).lastrowid


def undo(store, clock, log_id=0) -> dict:
    """撤回一次改动（不写是哪次就是最近一次）。之后那几件又动过的不撤，免得把新的盖掉。"""
    r = store.db.execute("SELECT * FROM focus_log WHERE undone_at IS NULL AND (? = 0 OR id = ?) ORDER BY id DESC LIMIT 1", (int(log_id or 0),) * 2).fetchone()
    if r is None:
        raise ToolError("没有能撤回的改动。")
    before = {int(k): v for k, v in json.loads(r["before"]).items()}
    now_rows = {x["id"]: x for x in items(store, *LEVELS)}
    if any(i not in now_rows or now_rows[i]["updated_at"] != r["at"] for i in before):
        raise ToolError("这几件之后又改过，没有撤回。发 /重点 看现在的清单。")
    with store.db:
        for i, x in before.items():
            if x is None:                       # 这次才添上的：清单里拿掉，说过什么还在 focus_log 里
                store.db.execute("DELETE FROM focus_items WHERE id = ?", (i,))
            else:
                _write(store, x)                # 连 updated_at 一起放回去：再往前的那次改动还能接着撤
        store.db.execute("UPDATE focus_log SET undone_at = ? WHERE id = ?", (clock.time(), r["id"]))
        if not started(store):                  # 唯一的一件撤掉了：那一块变回原来的文字
            store.set_block(BLOCK, store.kv_get(BEFORE) or "", actor="user", op="FOCUS")
            store.kv_set(BEFORE, None)
        else:
            _sync(store, "user")
    return dict(r)


def seen(store, clock, ids):
    """用户又提到了这几件：不算好多天没提。"""
    if ids := [int(i) for i in ids if str(i).isdigit()]:
        with store.db:
            store.db.execute(f"UPDATE focus_items SET seen_at = ? WHERE id IN ({','.join('?' * len(ids))})", (clock.time(), *ids))


def exported(store) -> list[dict]:
    rows = items(store, *LEVELS)
    return [{"key": "focus", "title": "重点清单", "rows": rows, "lines": [f"- {LEVELS[x['level']]}：{describe(x)}" for x in rows]}] if rows else []


# ---------------- 照它走 ----------------
def terms(text: str) -> set[str]:
    """名字里能认出是哪件事的词。"""
    import jieba
    return {w.lower() for w in jieba.cut_for_search(text) if len(w.strip()) >= 2 and not w.isdigit()} - GENERIC


def over(x: dict, today: str) -> bool:
    """到日子了，用户还没说接下来怎么办。"""
    return bool(x["until"]) and x["until"] < today and x["level"] in ("main", "side")


def serving(store):
    """返回 of(key, 名字) → 它为清单里哪一件服务，没有就 None。后台标过的听后台的，没标的按名字认。"""
    rows = {x["id"]: x for x in items(store, *LEVELS)}
    links, live = store.kv_get(LINKS) or {}, [(terms(x["text"]), x) for x in rows.values() if x["level"] != "done"]

    def of(key: str, title: str = "") -> dict | None:
        if key in links:
            return rows.get(links[key])
        have = terms(title) if title and live else set()
        return next((x for words, x in live if words & have), None)
    return of


def plan(store, clock) -> tuple[list[dict], list[dict]]:
    """早报“今日计划”里它自己的两份：（主线，同时在做的）。到了日子没定下一步的不排。"""
    today = clock.now().date()
    if not started(store):
        lines = [line.strip().lstrip("-*• ").strip() for line in (store.block(BLOCK) or {}).get("value", "").splitlines()]
        return [], [{"kind": BLOCK, "title": t[:80], "detail": "来自当前学习重心（current_focus）", "ref_id": f"focus:{i}"} for i, t in enumerate(lines) if t]

    def entry(x):
        left = (date.fromisoformat(x["until"]) - today).days if x["until"] else None
        when = "没定做到哪天" if left is None else "今天是最后一天" if left == 0 else f"到 {_day(x['until'])}，还有 {left} 天"
        return {"kind": BLOCK, "title": f"{'主线：' if x['level'] == 'main' else ''}{x['text']}", "detail": when, "ref_id": f"focus:{x['id']}"}
    rows = [x for x in items(store, "main", "side") if not over(x, today.isoformat())]
    return [entry(x) for x in rows if x["level"] == "main"], [entry(x) for x in rows if x["level"] == "side"]


def hold(store, clock, key: str, title: str) -> tuple[bool, str]:
    """到点的定时任务该不该先停、要带上哪句话：（先别跑，给任务看的说明）。为已经放下的事服务的照跑，但说清楚别催。"""
    x = serving(store)(key, title)
    if x is None:
        return False, ""
    if over(x, clock.now().date().isoformat()):
        return x["level"] == "main", f"「{x['text']}」{_day(x['until'])}到日子了，用户还没说接下来做什么：别当成还在赶"
    if x["level"] in ("parked", "done"):
        said = f"（原话：“{x['quote']}”）" if x["quote"] else ""
        return False, f"这个任务是为「{x['text']}」定的，用户 {x['since']} 说{'先放着' if x['level'] == 'parked' else '做完了，或者不做了'}{said}：别再催这件事"
    return False, ""


# ---------------- 问 ----------------
def _names(texts) -> str:
    return "、".join(f"「{t}」" for t in texts)


def question(store, clock) -> tuple[str, dict] | None:
    """今晚要不要问一件：到日子的先问，主线先问；然后是好多天没提的。返回（end / quiet, 哪一件）。"""
    today, now = clock.now().date().isoformat(), clock.time()
    rows = items(store, "main", "side")
    rested = lambda x: x["asked_at"] is None or now - x["asked_at"] > ASK_AGAIN * 86400
    if x := next((x for x in rows if x["until"] and x["until"] <= today and rested(x)), None):
        return "end", x
    if x := next((x for x in rows if not x["until"] and now - max(x["seen_at"], x["asked_at"] or 0) > QUIET[x["level"]] * 86400), None):
        return "quiet", x
    return None


def evening(store, clock, jobs=()) -> Section | None:
    """晚间消息里问的那一句。jobs：[(key, 名字)]，周期性的定时任务，好说清哪几个会先停着。真的发出去才算问过。"""
    if not started(store) and (lines := old_text(store).splitlines()) and not store.kv_get("focus_offered"):
        return Section(f"**🎯 你的“近期重心”还是一整块旧文字（{len(lines)} 行），有的可能早就过去了**\n"
                       "要不要理成一份短清单：主线、同时在做、先放着？理好了给你看，你点头才换。要的话发 `/重点 整理`，只提这一次。",
                       [row(button("理成清单", "primary", kind="focus_tidy", action="start"))], sent=lambda: store.kv_set("focus_offered", clock.time()))
    if (got := question(store, clock)) is None:
        return None
    why, x = got
    others = [o for o in items(store, "side") if o["id"] != x["id"]][:2]

    def asked():
        with store.db:
            store.db.execute("UPDATE focus_items SET asked_at = ? WHERE id = ?", (clock.time(), x["id"]))
    press = lambda label, action, style="default", **kw: button(label, style, kind="focus_ask", action=action, item=x["id"], **kw)
    if why == "quiet":
        days = int((clock.time() - x["seen_at"]) // 86400)
        return Section(f"**🎯 「{x['text']}」有 {days} 天没听你提了**\n还在做吗？在做就回一声，先放着或者做完了也直接说。",
                       [row(press("还在做", "keep"), press("先放着", "park"), press("做完了", "done"))], sent=asked)
    extend = press(f"再延 {EXTEND[x['level']]} 天", "extend")
    when = "今天" if x["until"] == clock.now().date().isoformat() else f" {_day(x['until'])}"
    if x["level"] == "side":
        return Section(f"**🎯 「{x['text']}」{when}到日子了**\n做完了吗？没做完就说延到哪天。", [row(press("做完了", "done"), extend, press("先放着", "park"))], sent=asked)
    of = serving(store)
    mine = [name for key, name in jobs if (o := of(key, name)) and o["id"] == x["id"]]
    text = [f"**🎯 主线「{x['text']}」{when}到日子了**", "接下来主线是什么？" + (f"你说过之后做「{x['next']}」。" if x["next"] else "")
            + (f"同时在做的有{_names(o['text'] for o in others)}。" if others else "")]
    if mine:
        text.append(f"没定之前，跟着它的{_names(mine)}先停着。")
    text.append("直接回我一句就行，比如“再延三天”。")
    return Section("\n".join(text), [row(*([press(f"接着做「{x['next']}」", "next", "primary")] if x["next"] else []),
                                         *(press(f"换成「{o['text']}」", "main", to=o["id"]) for o in others), extend, press("做完了，先空着", "done"))], sent=asked)


def morning(store, clock, jobs=()) -> Section | None:
    """主线到日子、用户还没回答：说一声跟着它的哪几个任务停着。每次到期只说一次。"""
    today, of = clock.now().date().isoformat(), serving(store)
    told = store.kv_get("focus_told") or {}
    for x in items(store, "main"):
        mine = [name for key, name in jobs if (o := of(key, name)) and o["id"] == x["id"]] if over(x, today) and told.get(str(x["id"])) != x["until"] else []
        if mine:
            return Section(f"**🎯 「{x['text']}」{_day(x['until'])}到日子了，还没定接下来做什么**\n跟着它的{_names(mine)}先停着，"
                           "你说一声延到哪天、或者换成什么，就接着跑。",
                           sent=lambda: store.kv_set("focus_told", {**told, str(x["id"]): x["until"]}))
    return None


def reminder(store, clock) -> str:
    """问过、还没回答的那一件，跟在用户的话后面带给模型：他可能正在回答。一天半以后就不带了。"""
    now, today = clock.time(), clock.now().date().isoformat()
    x = next((x for x in items(store, "main", "side") if x["asked_at"] and now - x["asked_at"] < 1.5 * 86400), None)
    if x is None:
        return ""
    why = "到日子了，问过他接下来做什么" if x["until"] and x["until"] <= today else "好多天没提，问过他还在不在做"
    return f"<focus_question>清单里的 [{x['id']}]「{x['text']}」{why}，他还没说。这句话要是在回答，就用 focus_set 改；在说别的事就不用管。</focus_question>"


def on_ask(gw, value: dict) -> dict:
    """晚间那一问的按钮。"""
    store, clock, act = gw.memory.store, gw.clock, value.get("action")
    try:
        x = get(store, value.get("item"))
        if x["level"] not in ("main", "side"):
            return {"text": f"「{x['text']}」已经是「{LEVELS[x['level']]}」了。", "tell": True}
        if act == "keep":
            seen(store, clock, [x["id"]])
            return {"text": "好，接着做。"}
        if act == "next":
            got = change(store, clock, text=x["next"], level="main", old_main="done")
        elif act == "main":
            got = change(store, clock, item=value.get("to"), level="main", old_main="done")
        elif act == "extend":
            day = max(clock.now().date(), date.fromisoformat(x["until"])) + timedelta(days=EXTEND[x["level"]])
            got = change(store, clock, item=x["id"], until=day.isoformat())
        else:
            got = change(store, clock, item=x["id"], level={"park": "parked"}.get(act, "done"))
    except ToolError as e:
        return {"text": str(e), "tell": True}
    gw.follow.focus_changed(got)
    return {"text": f"好，{told(got)}", "tell": True}


# ---------------- 给人看 ----------------
def told(got: dict) -> str:
    """一次改动说成一句话。"""
    x, moved = got["item"], got["moved"]
    gone = "" if not moved else "算做完了" if moved["to"] == "done" else f"挪到「{LEVELS[moved['to']]}」"
    return f"{LEVELS[x['level']]}：{describe(x)}" + (f"；原来的主线「{moved['text']}」{gone}" if moved else "") + "。"


def changed_card(got: dict) -> dict:
    x = got["item"]
    return card("重点改了", told(got) + (f"\n你说的是：“{x['quote']}”" if x["quote"] else ""), button("撤回", kind="focus_undo", action="undo", log=got["log"]))


def on_undo(gw, value: dict) -> dict:
    try:
        more = gw.follow.focus_changed(undo(gw.memory.store, gw.clock, value.get("log")))
    except ToolError as e:
        return {"text": str(e), "tell": True}
    return {"text": f"撤回了，清单回到原来的样子。{more}"}


def listing(store) -> str:
    out = [f"**{LEVELS[k]}**\n" + "\n".join(f"- [{x['id']}] {describe(x)}" for x in rows) for k in LIVE if (rows := items(store, k))]
    if not started(store):
        return "还没有重点清单。直接跟我说“最近主要在忙……”“……先放着”，或者发 `/重点 主线 <事> 到 <哪天>`。" + (
            "以前记的近期重心，发 `/重点 整理` 能整理成一份。" if old_text(store) else "")
    return "\n".join(out) or "清单现在是空的。"


def view(store, clock) -> dict:
    """画像页最上面那一块。"""
    today = clock.now().date().isoformat()
    show = lambda x: {k: x[k] for k in ("id", "text", "level", "since", "until", "next", "quote")} | {"over": over(x, today)}
    return {"started": started(store), "levels": {k: LEVELS[k] for k in LIVE}, "items": [show(x) for x in items(store)],
            "old": [] if started(store) else [t.strip() for t in old_text(store).splitlines() if t.strip()]}
