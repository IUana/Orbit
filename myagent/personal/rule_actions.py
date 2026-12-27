"""规则的命令和工具（D89）：/规则 和 rule_list / rule_add / rule_update 出自同一份定义。

是不是用户原话、有没有说“以后”由 guard 核对，只管模型调用；用户亲手敲的命令不用核对。
“整理 / 搬 / 记”是一次性的操作，记忆页上也有按钮，就不做成模型工具，免得每次请求都多带几份说明。
"""
from ..tools import ToolError, params
from . import rule_tidy, rule_watch
from .actions import Action
from .memory.text import check_verbatim, flat
from .rules import (MAX_PER_OCCASION, OCCASIONS, ONCE, add, check, current, describe, full_card, get, heard, label, lasting, move,
                    note_card, resolve, split_list, turn_off, turn_on)

RECENT = 3                  # 原话只在用户最近几句里核对：纠正是刚刚说的
USAGE = ("用法：/规则 看全部 · /规则 <场合> <怎么做> · 停用 <编号> · 恢复 <编号> · 场合 <编号> <场合> · 又犯 <编号>"
         " · 整理（把以前的纠正搬进来）")
STATES = {"off": "off", "停用": "off", "on": "on", "恢复": "on", "move": "move", "场合": "move", "missed": "missed", "又犯": "missed"}


def spec() -> tuple[str, dict]:
    """rule_add 给模型看的说明，由现有的几种场合拼成。"""
    kinds = "；".join(f"{o.label}（{o.when}）" for o in OCCASIONS.values())
    return ("用户纠正你、或者说以后该怎么做时用（“以后讲公式先说直觉”“别再用表格”），直接记、不用先问，用户能一键撤销。"
            "text 写成一句能照做的话；quote 原样摘抄用户的话，带上“以后 / 别再”这几个字。"
            f"occasion 选一种：{kinds}。拿不准就选范围小的。"
            "words 只在用户不想看到某个东西时填，用他说的词，逗号分隔。replaces 填被它取代的旧规则编号（<user_rules> 里方括号的数字）。"
            "用户没说以后都这样（“这次短一点”“太长了”），这次照做就行，不要记。",
            params(["text", "occasion", "quote"], text="string", occasion="string", quote="string", words="string", replaces="string"))


def make_rule_actions(store, clock, *, session, show_card, llm):
    """session() → 当前主会话；show_card(card, 文字版) → 发出去了没有；llm：整理旧纠正用的后台模型。"""
    said_lately = lambda: [t["text"] for t in session().user_turns()][-RECENT:]

    def verbatim(quote: str):
        if check_verbatim({"quote": [quote]}, said_lately()):
            raise ToolError(f"「{flat(quote, 60)}」不是用户刚说过的话。quote 要原样摘抄。")

    def guard_add(text="", occasion="", quote="", words="", replaces="", **_):
        key, said = resolve(occasion), said_lately()
        verbatim(quote)
        words = split_list(words) if OCCASIONS[key].words else []
        if made_up := [w for w in words if not any(w.lower() in t.lower() for t in said)]:
            raise ToolError(f"用户没提到 {'、'.join(made_up)}：words 只能用他说过的词，不要替他扩大范围。")
        if any(rule_watch.talking(store, clock, get(store, i)["id"]) for i in split_list(replaces, r"[,，、\s]+")):
            return                                                               # 正在商量怎么改这条，说的就是以后
        if not lasting(quote, said) and (not words or ONCE.search(quote)):       # “conda 不是要复习的概念”本身就是长期的
            raise ToolError("用户没说以后都这样：这段对话里照做就行，不用记。")

    def guard_update(action="", quote="", **_):
        if STATES.get(str(action).strip()) == "missed":
            verbatim(quote)

    async def rule_add(text: str, occasion: str, quote: str, words="", replaces="") -> str:
        draft = check(store, text=text, occasion=occasion, quote=quote, words=words, replaces=replaces)
        if draft["full"]:
            shown = await show_card(full_card(store, draft), f"「{label(draft['occasion'])}」的规则满了，先停用一条再记：/规则 停用 <编号>")
            return f"「{label(draft['occasion'])}」已经有 {MAX_PER_OCCASION} 条规则，还没记。" + (
                "换掉哪一条，在跟着这条回复的卡片上选。" if shown else "先发 /规则 看全部，停用一条再说一遍。")
        r = add(store, clock, draft, session=session().path.name)
        shown = await show_card(note_card(r), f"记住了：{describe(r)}。不要了发 `/规则 停用 {r['id']}`。")
        limit = "早晚报的版面和条目由代码排，这条只管得住模型写的那几句。" if r["occasion"] == "brief" and not r["words"] else ""
        return (f"已记下规则 [{r['id']}]：{describe(r)}。{limit}"
                + ("跟着这条回复的卡片上能改场合、也能不记，不用复述。" if shown else f"不要了发 `/规则 停用 {r['id']}`。"))

    def rule_list() -> str:
        rows, n = current(store), rule_watch.counts(store)
        out = []
        for k in dict.fromkeys([*OCCASIONS, *(r["occasion"] for r in rows)]):
            mine = [r for r in rows if r["occasion"] == k]
            if mine:
                out += [f"**{label(k)}**", *(f"- [{r['id']}] {r['text']}" + (f"（不出现：{'、'.join(r['words'])}）" if r["words"] else "")
                                             + f"　{heard(r)}　{rule_watch.tally(r, n.get(r['id']))}" for r in mine)]
        if asks := rule_watch.waiting(store, clock):
            out += ["**你说过不止一次，要不要记成规则**", *(f"- {h['text']}（{label(h['occasion'])}）：要就发 `/规则 记 {h['id']}`，不要发 `/规则 不记 {h['id']}`" for h in asks)]
        return "\n".join(out) or "还没有规则。直接跟我说“以后……”“别再……”就会记下来；以前说过的，发 `/规则 整理` 搬过来。"

    def rule_update(rule_id: int, action: str, occasion: str = "", quote: str = "") -> str:
        act = STATES.get(str(action).strip())
        if act == "off":
            return f"已停用：{describe(turn_off(store, clock, rule_id))}。想恢复发 `/规则 恢复 {rule_id}`。"
        if act == "on":
            return f"已恢复：{describe(turn_on(store, rule_id))}。"
        if act == "move":
            return f"改好了：{describe(move(store, rule_id, occasion))}。"
        if act == "missed":
            r = get(store, rule_id)
            new = rule_watch.pointed(store, clock, r, quote, session())
            return f"{'记了一次' if new else '这一次已经记过了'}：{describe(r)}，{rule_watch.tally(r, rule_watch.counts(store).get(r['id']))}。"
        raise ToolError("action 只能是 off（停用）、on（恢复）、move（换场合，要给 occasion）、missed（又没照做，要给 quote）。")

    async def rule_tidy_find(on_page: bool = False) -> str:
        """on_page：在记忆页上点的，清单就画在那一页，不用再往对话里发卡片。"""
        plan = await rule_tidy.find(llm, store, clock)
        if plan is None:
            return "画像和事实里没有找到要搬的纠正。"
        if on_page:
            return f"找到 {len(plan['rules'])} 条，核对一下再搬。"
        text = rule_tidy.describe(plan)
        how = "发 `/规则 搬` 全部搬过去，只搬几条就写序号：`/规则 搬 1 3`；不搬发 `/规则 不搬`。"
        return f"找到 {len(plan['rules'])} 条，清单在下面的卡片里。" + how if await show_card(rule_tidy.tidy_card(plan), text) else f"{text}\n{how}"

    async def rule_hint(hint_id, yes: bool) -> str:
        text, more = rule_watch.answer(store, clock, hint_id, yes)
        return text if more is None or await show_card(more, text) else "这种场合的规则满了，先停用一条，再发一遍。"

    def parse_update(arg: str) -> dict | None:
        w = arg.split()
        return {"rule_id": w[1], "action": w[0], "occasion": " ".join(w[2:])} if len(w) >= 2 and w[0] in STATES else None

    def parse_add(arg: str) -> dict | None:
        """用户亲手敲的：原话就是命令本身，不用核对，也不用写“以后”。"""
        name, _, text = arg.partition(" ")
        if not text.strip() or name not in {o.label for o in OCCASIONS.values()}:
            return None
        only_words = OCCASIONS[resolve(name)].words == "required"
        return {"text": f"不出现：{text.strip()}" if only_words else text.strip(), "occasion": name, "quote": text.strip(),
                "words": text if only_words else ""}

    def parse_bring(arg: str) -> dict | None:
        w = arg.split()
        return {"only": [int(x) for x in w[1:] if x.isdigit()]} if w and w[0] == "搬" else None

    def parse_hint(arg: str) -> dict | None:
        w = arg.split()
        return {"hint_id": w[1], "yes": w[0] == "记"} if len(w) == 2 and w[0] in ("记", "不记") else None

    def describe_update(a: dict) -> str:
        """审批卡片第一行：说清是哪一条，不只写编号。"""
        try:
            r = get(store, a.get("rule_id"))
        except ToolError:
            return f"没有编号为 {a.get('rule_id')} 的规则，允许了也不会改动任何东西"
        act = STATES.get(str(a.get("action")).strip())
        return {"move": f"把规则「{r['text']}」换到「{a.get('occasion')}」这种场合", "missed": f"记一次：规则「{r['text']}」又没照做"}.get(
            act, f"{'恢复' if act == 'on' else '停用'}规则「{r['text']}」（适用：{label(r['occasion'])}）")

    desc, schema = spec()
    typed = dict(schema=params([]), command="/规则", nl=False)          # 只有斜杠命令和页面按钮
    return [
        Action("rule_list", "列出用户定过的规则（编号、场合、原话、记下以后又犯了几次）。", rule_list, params([]), "/规则",
               lambda arg: None if arg.strip() else {}, read_only=True),
        Action("rule_update", "停用、恢复一条规则，换个场合，或者记一次“又没照做”。用户说“不用再先说直觉了”“那条只管讲知识的时候”时用；"
               "用户说你又没照某条做（“怎么又用表格”“说了先给结论”）时 action=missed，quote 原样摘抄他这句，然后照规则重新做。"
               "rule_id 是 <user_rules> 里方括号的数字，action：off / on / move（要给 occasion）/ missed（要给 quote）。",
               rule_update, params(["rule_id", "action"], rule_id="integer", action="string", occasion="string", quote="string"), "/规则", parse_update,
               auto=True, tool_guard=guard_update, describe=describe_update),
        Action("rule_add", desc, rule_add, schema, "/规则", parse_add, auto=True, tool_guard=guard_add,
               describe=lambda a: f"记一条规则（{a.get('occasion')}）：{a.get('text')}"),
        Action("rule_tidy", "", rule_tidy_find, parse=lambda arg: {} if arg.strip() == "整理" else None, **typed),
        Action("rule_bring", "", lambda only=(): rule_tidy.bring(store, clock, only), parse=parse_bring, **typed),
        Action("rule_leave", "", lambda: rule_tidy.drop(store), parse=lambda arg: {} if arg.strip() == "不搬" else None, **typed),
        Action("rule_hint", "", rule_hint, parse=parse_hint, **typed),
    ], {"/规则": USAGE}
