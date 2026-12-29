"""Facts 层：Mem0 的抽取 + 更新管线。

mode="update"（默认，Mem0 论文 arXiv:2504.19413 的两阶段做法）：
  1. 抽取：只读用户原话，输出候选事实和 importance。
  2. 比对：每条候选找 top-5 相似的现存事实，合并去重后把旧 id 换成 0,1,2… 的临时编号
     （Mem0 防止模型编造 UUID 的技巧），让模型对每条候选给出 ADD / UPDATE / DELETE / NOOP。
  3. 执行：UPDATE 和 DELETE 都是软操作，见 store.py。
mode="add_only"（Mem0 开源 v3 的做法）：一次调用只做 ADD，靠哈希去重，过时信息留给检索排序处理。
两种模式共用同一套存储和检索，报告里可以直接对比，“知识更新”类题目上的差别最明显。
"""
import hashlib
import logging
import re

from ...llm import parse_json
from ..clock import fmt_time
from .expiry import until_of
from .scope import label_of
from .write_filter import log_blocked

log = logging.getLogger("myagent.memory.facts")

_NON_WORD = re.compile(r"[\W_]+")      # 核对原话时忽略空白和标点（含全角），同 /复盘 和决定的核对
QUOTE_MAX = 120

EXTRACT_PROMPT = """你是个人助理的记忆抽取器。

<new_messages> 是用户刚说的话，只从这里抽取。<context> 是之前的几轮对话，只用来理解“那个”“它”指什么，不要从中抽取。
<existing> 是库里已有的相关记忆，只用来避免重复。

抽取关于用户本人、值得长期记住的信息：身份背景、偏好、习惯、计划、进展、决定、困难、承诺的截止时间。
- 每条一句话，自包含，主语写“用户”。
- 相对时间（昨天、下周三）换算成绝对日期；将来的事没说年份，就取今天之后最近的那一天（12 月说的“1 月 5 日提醒我”是明年）。
- 状态变了就写清楚变化：“用户把实验环境从 venv 换成了 conda”。
- 不要抽取：寒暄、一次性的提问本身、助手说的话、和用户无关的知识。
- 严禁抽取：API Key / Token / 密码 / Cookie / .env 配置值、身份证号或银行卡号、一次性终端报错堆栈或临时调试态、以及任何公司或实习相关的账号、邮箱、文档、代码仓库与内部项目信息。
- importance 1–10：1 是琐事；10 是会长期影响之后交流的事（截止日期、身份变化、强烈偏好）。
- quote：这条事实出自 <new_messages> 里用户的哪句话，原样摘抄一小段（不要改字、不要加时间戳，60 字以内）。
- space：这条事实以后主要在哪种场合用得上，三选一。
  - study：学习、科研、写代码、做项目（包括开发这个助理本身）、求职面试。
  - life：日常起居、花钱记账、出行、健康、家人朋友、娱乐、日常办事。
  - global：两种场合都用得上的，比如姓名、生日、时区、希望助理怎么回答。
  看内容本身，不看用户当时在聊什么；提醒按它提醒的那件事归类。
- until：只给一次性的事（某天的提醒、安排、待办），写它哪天过去，和 text 里的日期一致；长期有效的填 null。
  一句话里两种都有就拆成两条：“小林的生日是 3 月 8 日”长期有效，“3 月 8 日提醒用户给小林打电话”过了那天就没用了。

只输出 JSON：{{"facts": [{{"text": "...", "importance": 6, "quote": "...", "space": "study", "until": null}}]}}；没有值得记的就输出 {{"facts": []}}。

今天是 {today}。"""

UPDATE_PROMPT = """你在维护用户的长期记忆库。
<existing> 是库里的相关记忆（编号: 内容），<new_facts> 是刚抽取的新事实（编号: 内容）。

对每条新事实选一个操作：
- ADD：库里没有这条信息。
- UPDATE：它让某条已有记忆过时或需要补充。给出被替换的 target 编号，以及合并后的完整新内容 text。
- DELETE：用户明确否定或撤销了某条已有记忆，且没有替代内容。给出 target。
- NOOP：库里已经有等价的信息。
target 只能用 <existing> 里出现过的编号。

只输出 JSON：{{"ops": [{{"fact": 0, "op": "ADD"}}, {{"fact": 1, "op": "UPDATE", "target": 2, "text": "..."}}]}}

今天是 {today}。"""


def verified_quote(store, quote, user_texts) -> str | None:
    """D74 ⑤：模型给的 quote 必须真是某条用户消息的片段（忽略空白、标点、大小写），还要过写入过滤（原话里可能有密钥）。
    对不上或被拦就返回 None：事实照存，只是不带原话。"""
    q = str(quote or "").strip()[:QUOTE_MAX]
    n = _NON_WORD.sub("", q).lower()
    if len(n) < 4 or not any(n in _NON_WORD.sub("", t).lower() for t in user_texts):
        return None
    return None if store.check_write(q) else q


def is_rule(quote: str | None, rules: list[str]) -> bool:
    """这条事实的依据就是用户定规矩的那句话（D89）：规则表里有了，不再存一份。一句话里还说了别的，就照常存。"""
    n = _NON_WORD.sub("", quote or "").lower()
    return bool(n) and any(n in r or (r in n and len(r) >= 0.6 * len(n)) for r in (_NON_WORD.sub("", x).lower() for x in rules) if r)


def _with_quote(source: dict, quote: str | None, until: str | None = None) -> dict:
    """qv=1 标记“抽取时核对过原话”，原话覆盖率（指标）只算这些；side=auto 标记“分类是自动标的”（D79），改分类率只算这些。
    until：一次性的事哪天过去（D88）。"""
    return {**source, "qv": 1, "side": "auto", **({"quote": quote} if quote else {}), **({"until": until} if until else {})}


def _numbered(items) -> str:
    return "\n".join(f"{i}: {t}" for i, t in enumerate(items)) or "（无）"


async def extract_facts(llm, store, retriever, embedder, clock, *, user_turns, context, source,
                        mode="update", similar_k=5, space=None, watchers=(), session=None) -> dict:
    """watchers：顺便认一下别的事（用户在纠正助手、改了主意），不多一次调用。每个有 prompt() → (说明, 附的材料) 和 take(模型给的, 会话, 原话)。
    返回 {"ADD": n, "UPDATE": n, "DELETE": n, "NOOP": n, "BLOCKED": n, "importance": 累计重要度}。"""
    stats = {"ADD": 0, "UPDATE": 0, "DELETE": 0, "NOOP": 0, "BLOCKED": 0, "importance": 0.0}
    side = lambda f: space or label_of(f.get("space"))     # space：这一轮用的工具已经定了哪一边（D79）
    if not user_turns:
        return stats
    now = clock.now()
    today, day = fmt_time(now), now.date().isoformat()
    new_text = "\n".join(f"[{fmt_time(t['ts'])}] {t['text']}" for t in user_turns)
    ctx_text = "\n".join(f"{c['role']}: {c['text'][:300]}" for c in context) or "（无）"
    related = await retriever.search(new_text, k=10, kinds=("fact",), log=False)
    extra = [w.prompt() for w in watchers]
    raw = await llm.complete([
        {"role": "system", "content": EXTRACT_PROMPT.format(today=today) + "".join(ask for ask, _ in extra)},
        {"role": "user", "content": f"<context>\n{ctx_text}\n</context>\n\n<existing>\n"
                                    f"{_numbered([h.text for h in related])}\n</existing>\n\n"
                                    f"<new_messages>\n{new_text}\n</new_messages>{''.join(known for _, known in extra)}"},
    ], json_mode=True)
    got, said = parse_json(raw), [t["text"] for t in user_turns]
    for w in watchers:
        try:
            w.take(got, session, said)
        except Exception:       # 顺便认的出了错，不能连累事实
            log.exception("%s 没有登记成", type(w).__name__)
    facts = [f for f in got.get("facts", []) if str(f.get("text", "")).strip()]
    # 前置黑名单过滤：在向量化、比对和记日志前就截断敏感内容，防止明文密钥流入 embedder 或 NOOP/DELETE 日志
    allowed_facts = []
    for f in facts:
        blocked = store.check_write(f["text"])
        if blocked:
            store.log_blocked("BLOCKED", f["text"], blocked, actor="extractor")
            log_blocked(f["text"], reason=blocked, where="facts.extract", logger=log)
            stats["BLOCKED"] += 1
            continue
        allowed_facts.append(f)
    facts = allowed_facts
    for f in facts:
        f["quote"] = verified_quote(store, f.get("quote"), said)
        f["until"] = until_of(f.get("until"), f["text"], day)
    ruled = store.rule_quotes()
    facts = [f for f in facts if not is_rule(f["quote"], ruled)]
    if not facts:
        return stats
    vecs = await embedder.embed([f["text"] for f in facts])

    if mode == "add_only":
        seen = {hashlib.md5(h.text.encode()).hexdigest() for h in related}
        for f, v in zip(facts, vecs):
            blocked = store.check_write(f["text"])
            if blocked:
                store.log_blocked("BLOCKED", f["text"], blocked, actor="extractor")
                log_blocked(f["text"], reason=blocked, where="facts.add_only", logger=log)
                stats["BLOCKED"] += 1
                continue
            h = hashlib.md5(f["text"].encode()).hexdigest()
            if h in seen:
                stats["NOOP"] += 1
                continue
            seen.add(h)
            store.add("fact", f["text"], importance=f.get("importance", 5), vec=v,
                      source=_with_quote(source, f["quote"], f["until"]), space=side(f))
            stats["ADD"] += 1
            stats["importance"] += float(f.get("importance", 5))
        return stats

    # 第二阶段：每条新事实找相似的旧事实，合并成一张临时编号表
    existing, temp = [], {}
    for f in facts:
        for h in await retriever.search(f["text"], k=similar_k, kinds=("fact",), log=False):
            if h.id not in temp.values():
                temp[len(existing)] = h.id
                existing.append(h.text)
    if existing:
        raw = await llm.complete([
            {"role": "system", "content": UPDATE_PROMPT.format(today=today)},
            {"role": "user", "content": f"<existing>\n{_numbered(existing)}\n</existing>\n\n"
                                        f"<new_facts>\n{_numbered([f['text'] for f in facts])}\n</new_facts>"},
        ], json_mode=True)
        ops = {int(o["fact"]): o for o in parse_json(raw).get("ops", []) if str(o.get("fact", "")).isdigit()}
    else:
        ops = {}  # 库里没有相关记忆：全部 ADD，省一次调用

    touched = set()
    for i, (f, v) in enumerate(zip(facts, vecs)):
        op = ops.get(i, {"op": "ADD"})
        kind = str(op.get("op", "ADD")).upper()
        imp = float(f.get("importance", 5))
        try:
            target = temp.get(int(op.get("target")))
        except (TypeError, ValueError):
            target = None
        if kind in ("UPDATE", "DELETE") and (target is None or target in touched):
            kind = "ADD" if kind == "UPDATE" else "NOOP"   # 编号无效或这一批里已经改过：降级处理，不冒险
        if kind == "UPDATE":
            text = str(op.get("text") or f["text"])
            blocked = store.check_write(text)
            if blocked:
                store.log_blocked("BLOCKED", text, blocked, actor="extractor", memory_id=target)
                log_blocked(text, reason=blocked, where="facts.update", logger=log)
                stats["BLOCKED"] += 1
                continue
            vec = v if text == f["text"] else (await embedder.embed([text]))[0]
            old = store.get(target)
            # 旧的本来就是一次性的，改期后才接着算一次性：“小林的生日”和“那天提醒我”并成一条时，不能跟着提醒一起过期
            until = until_of(f["until"], text, day) if old["source"].get("until") else None
            store.supersede(target, text, importance=max(imp, old["importance"]), vec=vec, source=_with_quote(source, f["quote"], until),
                            reason=f"新事实：{f['text']}")
            touched.add(target)
        elif kind == "DELETE":
            store.expire(target, reason=f"新事实：{f['text']}")
            touched.add(target)
        elif kind == "NOOP":
            store.log("NOOP", None, None, f["text"], "extractor")
        else:
            kind = "ADD"
            blocked = store.check_write(f["text"])
            if blocked:
                store.log_blocked("BLOCKED", f["text"], blocked, actor="extractor")
                log_blocked(f["text"], reason=blocked, where="facts.add", logger=log)
                stats["BLOCKED"] += 1
                continue
            store.add("fact", f["text"], importance=imp, vec=v, source=_with_quote(source, f["quote"], f["until"]), space=side(f))
        stats[kind] += 1
        if kind in ("ADD", "UPDATE"):
            stats["importance"] += imp
    return stats


def source_of(session, start, end) -> dict:
    """来源记到会话文件和事件区间，/inspect 能从一条事实点回原话。origin=owner：只来自主人亲口说的话。"""
    return {"origin": "owner", "session": session.path.name, "events": [start, end]}