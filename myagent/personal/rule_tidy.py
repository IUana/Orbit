"""把以前散在画像和事实里的纠正搬进规则（D89 第 2 次）。

有规则表之前，“写邮件先说要求”这类话在画像里一份、事实里又一两份，改了一处别处还在。这里只在用户要的时候跑一次：
代码挑出像“以后怎么做”的旧记录 → 一次模型调用合并成十条以内 → 用户看清单、点一次才搬。

- 清单里每条都列出它来自哪几条旧记录。模型只给编号，原文由代码取。
- 画像里一行常混着别的信息（称呼、项目）。只去掉属于规则的那几小句，剩下的必须和原文一字不差，由代码核对；
  对不上就整行留着，宁可多一份也不能丢信息。
- 事实只停用，记忆页能恢复（不变量 4）；画像行的原文留在规则的来源里和变更记录里。
"""
import json
import re
import uuid

from ..llm import parse_json
from ..tools import ToolError
from . import rules
from .cards import button, card
from .clock import fmt_time
from .memory.text import flat, squeeze
from .profile import parse_proactive_prefs

KV = "rule_tidy"
MAX, POOL = 10, 60
BLOCKS = {"user_profile": "画像", "study_profile": "学习画像", "life_profile": "生活画像", "proactive_prefs": "主动消息偏好"}
LOOKS = re.compile(r"希望|要求|偏好|喜欢|不要|别|不用|以后|先给|先说|讲解|解释|回答|回复|称呼|不属于|不应|当作|一律|默认")
NOT = re.compile(r"提醒(?:自己|用户|他|她)")         # 提醒和待办里也有“要求助手”，不是规矩

PROMPT = """你在整理个人助理的记忆。<old> 是画像和事实里的旧记录（编号: 内容），其中有些是用户要求助手以后怎么说、怎么做的，要搬进规则表。
- 只挑“助手该怎么说、怎么做”的长期要求。用户是谁、在做什么、项目进展、提醒和计划、想给产品加什么功能、记账怎么归类，都不是。
- 说的是同一件事就合并成一条，from 列出全部编号；前后矛盾的以日期新的为准。
- text 写成一句能照做的话，{text_max} 字以内，不加记录里没有的要求。
- occasion 只能是：{occasions}。拿不准就选范围小的。
- words 只在“不想看到某样东西”时填，用记录里的原词；“复习推荐”这类按词屏蔽的场合必须填。
- <rules> 是已有的规则。旧记录说的已经在里面了，就填 rule：它的编号，不写 text。
- rest：每个用到的编号都要写。这条记录去掉搬走的要求之后还剩什么信息，只能整小句地删，留下的每一小句和原文一字不差；没有别的信息就写空串。
最多 {max} 条，没有就是空的。
只输出 JSON：{{"rules": [{{"text": "...", "occasion": "...", "words": [], "rule": null, "from": [0, 3]}}], "rest": {{"0": "", "3": "用户叫小林。"}}}}"""


def sources(store) -> list[dict]:
    """像“以后怎么做”的旧记录：画像的行，和生效的事实（新的在前）。“关注主题：”“屏蔽主题：”这几种行代码在读，不能搬。"""
    out = [{"block": b["label"], "text": line.strip()} for b in store.blocks() if b["label"] in BLOCKS
           for line in (b["value"] or "").splitlines() if LOOKS.search(line) and not any(parse_proactive_prefs(line).values())]
    out += [{"fact": m["id"], "text": m["text"], "quote": m["source"].get("quote"), "ts": m["created_at"]} for m in store.select(("fact",))
            if LOOKS.search(m["text"]) and not NOT.search(m["text"]) and not m["source"].get("until")]
    return out[:POOL]


def only_cut(rest: str, text: str) -> bool:
    """rest 是不是只从原文里整小句地删：留下的每一小句都在原文里、一字不差、先后不变。
    不能放宽成“只删字”：“不要客套”删一个字就成了“要客套”。"""
    clauses = lambda t: [c for x in re.split(r"[，。；：、！？,;:!?()（）\n]", t) if (c := squeeze(x))]
    left, whole = clauses(rest), clauses(text)
    whole_iter = iter(whole)
    return all(c in whole_iter for c in left) and len(left) < len(whole)


async def find(llm, store, clock) -> dict | None:
    """出一份待确认的清单，存进 kv；没有可搬的返回 None。"""
    old = sources(store)
    if not old:
        return None
    system = PROMPT.format(text_max=rules.TEXT_MAX, max=MAX, occasions="、".join(
        f"{o.label}{'（按词屏蔽）' if o.words else ''}" for o in rules.OCCASIONS.values()))
    listed = "\n".join(f"{i}: {s['text']}" + (f"（{fmt_time(s['ts'])[:10]} 记下）" if "ts" in s else "") for i, s in enumerate(old))
    have = "\n".join(f"{r['id']}: {rules.describe(r)}" for r in rules.current(store)) or "（无）"
    got = parse_json(await llm.complete([{"role": "system", "content": system},
                                         {"role": "user", "content": f"<rules>\n{have}\n</rules>\n\n<old>\n{listed}\n</old>"}], json_mode=True))
    items = [x for r in (got.get("rules") or [])[:MAX] if isinstance(r, dict) and (x := _item(store, r, old))]
    if not items:
        return None
    left = got.get("rest") if isinstance(got.get("rest"), dict) else {}
    used = sorted({n for x in items for n in x["from"]})
    for n in used:       # 没说剩什么、或者改写过的：整条留着
        rest = left.get(str(n))
        old[n]["rest"] = flat(rest) if isinstance(rest, str) and (not rest.strip() or only_cut(rest, old[n]["text"])) else None
    plan = {"id": f"rt-{uuid.uuid4().hex[:8]}", "at": clock.time(), "rules": items, "old": {str(n): old[n] for n in used}}
    store.kv_set(KV, plan)
    return plan


def _item(store, r: dict, old: list[dict]) -> dict | None:
    """核对模型给的一条：编号真的有、场合存在、屏蔽词出自原文、过写入过滤。"""
    nums = sorted({n for n in (r.get("from") or []) if isinstance(n, int) and 0 <= n < len(old)}) if isinstance(r.get("from"), list) else []
    if not nums:
        return None
    try:
        if r.get("rule"):
            have = rules.get(store, r["rule"])
            return {"rule": have["id"], "text": have["text"], "occasion": have["occasion"], "words": have["words"], "from": nums} if have["valid_to"] is None else None
        said = "\n".join(old[n]["text"] for n in nums)
        words = [w for w in rules.split_list(r.get("words")) if rules.mentions(said, str(w))]
        quote = next((old[n]["quote"] for n in nums if old[n].get("quote")), None) or rules.OLD + old[nums[0]]["text"]
        draft = rules.check(store, text=r.get("text"), occasion=r.get("occasion"), quote=quote, words=words)
    except ToolError:
        return None
    return {**{k: draft[k] for k in ("text", "occasion", "quote", "words")}, "rule": None, "from": nums}


def pending(store) -> dict | None:
    return store.kv_get(KV)


def describe(plan: dict) -> str:
    out = []
    for i, x in enumerate(plan["rules"], 1):
        out.append(f"{i}. **{x['text']}**（{rules.label(x['occasion'])}{'，已经有这条规则' if x['rule'] else ''}）")
        out += [f"　来自{_where(s)}：{flat(s['text'], 60)}{'…' if len(s['text']) > 60 else ''}" for s in (plan["old"][str(n)] for n in x["from"])]
    return "\n".join([*out, "", after(plan)])


def _where(s: dict) -> str:
    return BLOCKS[s["block"]] if "block" in s else "事实"


def after(plan: dict) -> str:
    """搬完之后旧记录会怎么变，点之前就说清楚。"""
    old = list(plan["old"].values())
    drop = sum(s["rest"] == "" for s in old if "block" in s)
    off = sum(s["rest"] == "" for s in old if "fact" in s)
    cut = [s["rest"] for s in old if "block" in s and s["rest"]]
    keep = len(old) - drop - off - len(cut)
    parts = ([f"画像去掉 {drop} 行"] if drop else []) + [f"画像有一行只留下“{flat(x, 60)}”" for x in cut] + (
        [f"{off} 条事实停用（记忆页能恢复）"] if off else []) + ([f"{keep} 条还有别的内容，原样留着"] if keep else [])
    return "搬完之后：" + "；".join(parts) + "。"


def bring(store, clock, only=None) -> str:
    """搬。only：只搬这几条（清单里的序号）。没搬成的那条，它的旧记录不动。"""
    plan = pending(store)
    if not plan:
        raise ToolError("没有待搬的清单，先发 /规则 整理。")
    picked = [x for i, x in enumerate(plan["rules"], 1) if not only or i in only]
    if not picked:
        raise ToolError(f"清单里只有 1 到 {len(plan['rules'])}。")
    done, failed = [], []
    for x in picked:
        try:
            if x["rule"]:
                if rules.get(store, x["rule"])["valid_to"] is not None:
                    raise ToolError("规则已经停用")
            else:
                draft = rules.check(store, text=x["text"], occasion=x["occasion"], quote=x["quote"], words=x["words"])
                if draft["full"]:
                    raise ToolError(f"「{rules.label(x['occasion'])}」满了")
                rules.add(store, clock, draft)
            done.append(x)
        except ToolError as e:
            failed.append(f"{x['text']}（{e}）")
    # 一条旧记录里的几个要求都搬走了，才动它
    waiting = {n for x in plan["rules"] if x not in done for n in x["from"]}
    gone = {n for x in done for n in x["from"]} - waiting
    cut, off = 0, 0
    for n in gone:
        s = plan["old"][str(n)]
        if "block" in s:
            cut += s["rest"] is not None and _cut(store, s)
        elif s["rest"] == "":
            off += store.disable(s["fact"], reason="搬进了规则")
    store.kv_set(KV, None)
    return "；".join([f"搬了 {len(done)} 条规则", *([f"画像改了 {cut} 行"] if cut else []), *([f"停用了 {off} 条重复的事实"] if off else []),
                     *([f"没搬成：{'、'.join(failed)}"] if failed else [])]) + "。发 /规则 看全部。"


def _cut(store, s: dict) -> bool:
    """改画像里的那一行。出清单之后用户又改过它，就不动。"""
    lines = (store.block(s["block"])["value"] or "").splitlines()
    at = next((i for i, line in enumerate(lines) if line.strip() == s["text"]), None)
    if at is None:
        return False
    store.set_block(s["block"], "\n".join([*lines[:at], *([s["rest"]] if s["rest"] else []), *lines[at + 1:]]), actor="user", op="RULE_TIDY")
    return True


def drop(store) -> str:
    store.kv_set(KV, None)
    return "好，先不搬。想搬的时候发 /规则 整理。"


def tidy_card(plan: dict) -> dict:
    press = lambda label, action, style="default": button(label, style, kind="rule_tidy", action=action, plan=plan["id"])
    return card("这些旧的纠正搬到规则里？", describe(plan), press("全部搬过去", "bring", "primary"), press("先不搬", "leave"))


def on_card(gw, value: dict) -> dict | None:
    store, plan = gw.memory.store, pending(gw.memory.store)
    if not plan or plan["id"] != value.get("plan"):
        return None
    return {"text": bring(store, gw.clock) if value.get("action") == "bring" else drop(store), "tell": True}


def view(store) -> dict | None:
    """给记忆页的清单。"""
    plan = pending(store)
    return plan and {"id": plan["id"], "after": after(plan), "rules": [
        {"n": i, "text": x["text"], "occasion": rules.label(x["occasion"]), "have": bool(x["rule"]),
         "from": [{"where": _where(s), "text": s["text"]} for s in (plan["old"][str(n)] for n in x["from"])]}
        for i, x in enumerate(plan["rules"], 1)]}
