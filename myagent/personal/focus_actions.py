"""重点清单的命令和工具（D100）：/重点 和 focus_list / focus_set 出自同一份定义，加上把以前那一大块近期重心理成清单。

是不是用户原话、是不是只说今天，由 guard 核对，只管模型调用；用户亲手敲的命令、点的按钮不用核对。
"""
import re
import uuid
from datetime import date

from ..llm import parse_json
from ..tools import ToolError, params
from . import focus
from .actions import Action
from .cards import button, card
from .memory.text import check_verbatim, flat, squeeze

RECENT = 3                  # 原话只在用户最近几句里核对
TIDY = "focus_tidy"         # kv：理好了、等用户点头的那一份
TODAY = re.compile(r"(?<!不是)(?<!不用)今天|今晚|今早|明天|明早|明晚|这会儿|现在先|先不急着")
FROM_NOW = re.compile(r"(?:从|打)?(?:今天|今晚|明天|现在)(?:开始|起)|以后|之后|这(?:几|两|段|阵|个|周)|最近|接下来|主线|暂时")
STATES = {"主线": "main", "main": "main", "同时": "side", "同时在做": "side", "side": "side", "放下": "parked", "先放着": "parked", "parked": "parked",
          "完成": "done", "做完": "done", "做完了": "done", "不做了": "done", "done": "done"}
USAGE = ("用法：/重点 看全部 · 主线 <事> [到 <哪天>] · 同时 <事> · 放下 <编号> · 完成 <编号> · 延 <编号> <到哪天> · 撤回 · 整理（把以前的近期重心理成清单）"
         " · 改 <编号> [序号] / 不改 <编号> / 还原 <编号>（改了主意之后牵连到的几处）")

PROMPT = """你在把用户以前随手记的“近期重心”理成一份短清单。<old> 是旧记录（编号: 内容），<recent> 是最近的事实，<running> 是还在跑的提醒、任务和目标。
每件事放进一档：
- main：现在最主要在忙的一件，最多 1 件，没有就不写。
- side：同时在做的，最多 3 件。
- parked：说过先放着、有空再做的。
已经做完的、过去了的、只是一次性的安排都不要写。前后说法不一样的，以日期新的为准；<recent> 比 <old> 新。
- text：这件事的短名字，{text_max} 字以内，用记录里的词，不要加记录里没有的内容。
- until：记录里写了做到哪天才填 YYYY-MM-DD，没写就 null。
- next：记录里说了做完之后接着做什么才填，没有就空着。
- from：依据是 <old> 的哪几条、<recent> 的哪几条，编号照抄（比如 "o2"、"r5"），必填。
只输出 JSON：{{"items": [{{"text": "...", "level": "main", "until": null, "next": "", "from": ["o0"]}}]}}
今天是 {today}。"""


def today_only(quote: str) -> bool:
    """“今天先不背单词了”只管今天，不改清单。"""
    return bool(TODAY.search(quote)) and not FROM_NOW.search(quote)


async def tidy(llm, store, clock, running=()) -> dict | None:
    """以前那几行 → 一份待确认的清单，存进 kv。没有可理的返回 None。依据、日期由代码核对。"""
    old = [t.strip() for t in focus.old_text(store).splitlines() if t.strip()]
    if not old:
        return None
    recent = [m["text"] for m in store.select(("fact",))[:25]]
    listed = lambda mark, rows: "\n".join(f"{mark}{i}: {t}" for i, t in enumerate(rows)) or "（无）"
    today = clock.now().date()
    got = parse_json(await llm.complete([
        {"role": "system", "content": PROMPT.format(text_max=focus.TEXT_MAX, today=today)},
        {"role": "user", "content": f"<old>\n{listed('o', old)}\n</old>\n\n<recent>\n{listed('r', recent)}\n</recent>\n\n<running>\n"
                                    + ("\n".join(running) or "（无）") + "\n</running>"}], json_mode=True))
    source = {**{f"o{i}": t for i, t in enumerate(old)}, **{f"r{i}": t for i, t in enumerate(recent)}}
    rows = []
    for x in [x for x in (got.get("items") or []) if isinstance(x, dict)][:10]:
        said = [source[n] for n in (x.get("from") if isinstance(x.get("from"), list) else []) if n in source]
        text = flat(x.get("text"), focus.TEXT_MAX)
        if not said or not text or x.get("level") not in focus.LIVE or store.check_write(text):
            continue
        nxt = flat(x.get("next"), focus.TEXT_MAX)
        rows.append({"text": text, "level": x["level"], "until": _until(x.get("until"), said, today), "quote": "",
                     "next": nxt if focus.terms(nxt) & focus.terms(" ".join(said)) else "", "from": flat(said[0], 60)})
    rows.sort(key=lambda r: focus.LIVE.index(r["level"]))
    if not rows:
        return None
    plan = {"id": f"ft-{uuid.uuid4().hex[:8]}", "rows": rows}
    store.kv_set(TIDY, plan)
    return plan


def _until(text, said: list[str], today: date) -> str | None:
    """模型填的日期要在依据里看得到那个日子，而且还没过。"""
    try:
        day = date.fromisoformat(str(text))
    except ValueError:
        return None
    return day.isoformat() if day >= today and any(re.search(rf"(?<!\d)0?{day.month}\s*[月/.-]\s*0?{day.day}(?!\d)", t) for t in said) else None


def describe(plan: dict) -> str:
    out = []
    for level in focus.LIVE:
        if rows := [r for r in plan["rows"] if r["level"] == level]:
            out += [f"**{focus.LEVELS[level]}**", *(f"- {focus.describe(r)}\n　来自：{r['from']}" for r in rows)]
    return "\n".join([*out, "", "没写进来的旧内容会收起来，不删。"])


def use(store, clock) -> str:
    plan = store.kv_get(TIDY)
    if not plan:
        raise ToolError("没有等你点头的清单，先发 /重点 整理。")
    got = focus.adopt(store, clock, plan["rows"])
    store.kv_set(TIDY, None)
    return f"清单建好了：{'、'.join(got['added'])}。" + (f"放不下的：{'、'.join(got['left'])}。" if got["left"] else "") + "发 /重点 看，或者到画像页改。"


def drop(store) -> str:
    store.kv_set(TIDY, None)
    return "好，先不用。最近在忙什么直接跟我说，我来记。"


def view(store, clock) -> dict:
    """清单，和等着点头的草稿。"""
    plan = store.kv_get(TIDY)
    return {**focus.view(store, clock), "draft": plan and [{**r, "label": focus.LEVELS[r["level"]]} for r in plan["rows"]]}


def tidy_card(plan: dict) -> dict:
    press = lambda label, action, style="default": button(label, style, kind="focus_tidy", action=action, plan=plan["id"])
    return card("这份清单对吗？", describe(plan), press("就用这份", "use", "primary"), press("都不要", "drop"))


def on_tidy(gw, value: dict) -> dict | None:
    store, act, plan = gw.memory.store, value.get("action"), gw.memory.store.kv_get(TIDY)
    if act == "start":                      # 晚间消息里的“帮我理一下”
        async def run():
            got = await tidy(gw.memory.llm, store, gw.clock, gw.running_titles())
            if got is None:
                return {"text": "以前的近期重心里没有找到还在做的事。最近在忙什么，直接跟我说一声。", "tell": True}
            await gw.recovery.bring(tidy_card(got), describe(got) + "\n就用这份的话发 `/重点 用`。", value.get("channel"))
            return {"text": "理好了，清单在下面的卡片里。"}
        return run()
    if not plan or plan["id"] != value.get("plan"):
        return None
    return {"text": use(store, gw.clock) if act == "use" else drop(store), "tell": True}


def make_focus_actions(store, clock, *, session, show_card, llm, changed, running, more):
    """changed(改动) → 要补的一句：清单动了，连带检查从这里开始（follow.py）；running() → 还在跑的东西的名字；more() → 还没跟着改的几处。"""
    said_lately = lambda: [t["text"] for t in session().user_turns()][-RECENT:]
    today = lambda: clock.now().date()

    def guard_set(quote="", until="", **_):
        said = said_lately()
        if check_verbatim({"quote": [quote]}, said):
            raise ToolError(f"「{flat(quote, 60)}」不是用户刚说过的话。quote 要原样摘抄。")
        if today_only(next((t for t in said if squeeze(quote) in squeeze(t)), quote)):
            raise ToolError("他说的只管今天：这次照做就行，清单不用改。")
        if flat(until) and not focus.NO_END.search(flat(until)) and not any(squeeze(until) in squeeze(t) for t in said):
            raise ToolError(f"「{flat(until, 30)}」他没说过。until 照抄他说的那几个字（“下周五”“1 月 10 日”），没说就空着，不要自己算。")

    def put(what, level, quote, until, then, item, by) -> dict:
        key = STATES.get(str(level).strip())
        if level and key is None:
            raise ToolError("level 只能是 main（主线）、side（同时在做）、parked（先放着）、done（做完了或不做了）。")
        got = focus.change(store, clock, item=item, text=what, level=key or "", until=focus.parse_until(until, today()) if flat(until) else focus.KEEP,
                           next_step=then or None, quote=quote, session=session().path.name, by=by)
        changed(got)
        return got

    def focus_edit(what: str = "", level: str = "", quote: str = "", until: str = "", item: int = 0) -> str:
        """用户亲手敲的、点的：不用再给他一张能撤回的卡片。"""
        return "改好了。" + focus.told(put(what, level, quote, until, "", item, "user"))

    async def focus_set(quote: str, what: str = "", level: str = "", until: str = "", next: str = "", item: int = 0) -> str:
        got = put(what, level, quote, until, next, item, "agent")
        shown = await show_card(focus.changed_card(got), f"{focus.told(got)}\n不对的话发 `/重点 撤回`。")
        return f"清单改好了。{focus.told(got)}" + ("跟着这条回复的卡片能撤回，不用复述。" if shown else "不对的话发 `/重点 撤回`。")

    async def focus_tidy(on_page: bool = False) -> str:
        """on_page：在画像页上点的，草稿就画在那一页，不用再往对话里发卡片。"""
        plan = await tidy(llm, store, clock, running())
        if plan is None:
            return "以前的近期重心里没有找到还在做的事。最近在忙什么，直接跟我说一声。"
        if on_page:
            return "理好了，看一眼再用。"
        text = describe(plan)
        return "理好了，清单在下面的卡片里。" if await show_card(tidy_card(plan), text) else f"{text}\n就用这份的话发 `/重点 用`，不要发 `/重点 不用`。"

    def focus_undo(log: int = 0) -> str:
        more = changed(focus.undo(store, clock, log))
        return f"撤回了。{more}\n" + focus.listing(store)

    def parse_set(arg: str) -> dict | None:
        """/重点 主线 <事> [到 <哪天>] · 同时 … · 放下 <编号或名字> · 完成 … · 延 <编号> <哪天>。"""
        verb, _, rest = arg.partition(" ")
        rest = rest.strip()
        if not rest or (verb != "延" and verb not in STATES):
            return None
        head, _, tail = rest.partition(" ")
        if verb == "延":
            return {"item": head, "until": tail or "不限"}
        m = re.search(r"\s+(?:做?到|截至|截止)\s*(\S.*)$", rest)
        what, until = (rest[:m.start()], m[1]) if m else (rest, "")
        by_id = {"item": what} if what.isdigit() else {"what": what}
        return {**by_id, "level": verb, "until": until, "quote": "" if what.isdigit() else what}

    typed = dict(schema=params([]), command="/重点", nl=False)
    return [
        Action("focus_list", "看用户的重点清单：主线、同时在做的、先放着的，各从哪天到哪天。", lambda: focus.listing(store) + more(), params([]), "/重点",
               lambda arg: None if arg.strip() else {}, read_only=True),
        Action("focus_set", "改用户的重点清单（<core_memory> 里的 current_focus）。用户说最近主要忙什么、同时在做什么、哪件先放着、哪件做完或不做了、改到哪天时，"
               "直接改、不用先问，他能一键撤回。改清单上已有的一件给 item（方括号里的编号），新的一件给 what（短名字，40 字以内）。"
               "level：main 主线（只有一件，换上去的会把原来那件挤下来）/ side 同时在做 / parked 先放着（“想起来再做”“有空再说”也是）/ done 做完了或不做了；只改日期可以不给。"
               "quote 原样摘抄他这句话；until 照抄他说的期限（“下周五”“1 月 10 日”“不限”），没说就空着；next 是他说的做完之后接着做什么。"
               "只管今天的（“今天先不学了”）不要改清单；一次性的安排用提醒，不放这里。",
               focus_set, params(["quote"], quote="string", what="string", level="string", until="string", next="string", item="integer"),
               auto=True, tool_guard=guard_set, describe=lambda a: f"改重点清单：{a.get('what') or a.get('item')} → {a.get('level') or a.get('until')}"),
        Action("focus_edit", "", focus_edit, parse=parse_set, **typed),
        Action("focus_undo", "", focus_undo, parse=lambda arg: {} if arg.strip() in ("撤回", "撤销") else None, **typed),
        Action("focus_tidy", "", focus_tidy, parse=lambda arg: {} if arg.strip() == "整理" else None, **typed),
        Action("focus_use", "", lambda: use(store, clock), parse=lambda arg: {} if arg.strip() == "用" else None, **typed),
        Action("focus_drop", "", lambda: drop(store), parse=lambda arg: {} if arg.strip() == "不用" else None, **typed),
    ], {"/重点": USAGE}
