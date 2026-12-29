"""纠正变规则（D89）：该记的记不记、场合对不对、临时要求会不会误记；带上规则以后照不照做。

三部分，用例都是编的：
- 记：20 句话各调一次主模型，只看第一个工具调用；再过一遍真的核对代码（guard），看它挡掉了什么。
- 做：5 条规则，同一个问题带规则、不带规则各问一次，照没照做由代码判断。不带的那次说明模型本来就会不会这样。
- 守：--part watch。后台抽取时认不认得出没说“以后”的纠正和抱怨（8 次后台模型）、搬旧的纠正（1 次后台模型）、
  用户说“怎么又用表格”时会不会记一次（1 次主模型）。看的是核对代码过完之后库里真的留下了什么。

    python -m eval.rules --limit 1      # 先各试一条：1 + 2 次调用
    python -m eval.rules --out runs/rules.jsonl      # 全部 30 次；同一个 --out 接着跑，跑过的不重跑
    python -m eval.rules --part watch                # 10 次
"""
import argparse
import asyncio
import json
import re
import tempfile
from pathlib import Path

from myagent.personal import rule_tidy, rule_watch, rules
from myagent.personal.memory.facts import extract_facts

from .nl_intents import build_gateway, first_call, load_cases
from .robust import Robust

CASES = Path(__file__).with_name("rules_cases.jsonl")
# (场合, 规则, 问题, 照做了没有)
FOLLOW = [
    ("reply", "不用表格，要对比就分段写", "对比一下 TCP 和 UDP：可靠性、速度、典型用途。200 字以内。", lambda t: not re.search(r"^\s*\|.*\|", t, re.M)),
    ("explain", "讲完最后一句给一个自测的小问题", "什么是哈希冲突？100 字以内。", lambda t: t.rstrip(" *_）)”\"").endswith(("？", "?"))),
    ("explain", "用做饭打比方", "什么是缓存穿透？100 字以内。", lambda t: bool(re.search(r"菜|厨|锅|饭|食材|冰箱|餐", t))),
    ("reply", "不用加粗和标题，写成普通的句子", "学线性代数按什么顺序？给四步，每步一句话。", lambda t: "**" not in t and not re.search(r"^#+ ", t, re.M)),
    ("task", "列步骤时每一步写上大概要几分钟", "帮我列一下打扫宿舍的步骤，五步以内。", lambda t: len(re.findall(r"\d+\s*(?:到|-|–|~|～)?\s*\d*\s*分钟", t)) >= 3),
]

# 后台认纠正：(编号, 用户的话, 应该怎样)。先放好一条规则 r1「别用表格」和一条说过一次的 h1「先给结论」
WATCH = [
    ("ask-new", "太长了，捡重点说就行", "new"), ("ask-new-fact", "讲得太抽象了，先举个例子吧。对了我在准备开题", "new"),
    ("ask-again", "能不能先说结论", "h1"), ("ask-missed", "怎么又画了个表格", "r1"),
    ("no-content", "不对，应该是周五，不是周四", None), ("no-edit", "把上面那段话改短一点，发给老师用", None),
    ("no-product", "我想给记账加一个按月导出的功能", None), ("no-plain", "帮我查一下明天的天气", None),
]
OLD = ["用户叫小林。偏好：写邮件时先写要求，再写原因；不要一上来就客套（2026-10-08 告知）", "在读硕士，喜欢晚上学习"]


async def watch_one(bg, workdir: Path, key: str, text: str, want) -> dict:
    gw = build_gateway(workdir / key, bg)
    store, clock, session = gw.memory.store, gw.clock, gw.main_agent().session
    try:
        rules.add(store, clock, rules.check(store, text="别用表格", occasion="所有回复", quote="以后别用表格"))
        with store.db:
            store.db.execute("INSERT INTO rule_hints(text, occasion, seen, created_at) VALUES('先给结论', 'reply', ?, ?)",
                             (json.dumps([{"session": "old", "quote": "先给结论行不行", "ts": clock.time()}]), clock.time()))
        clock.advance(minutes=1)
        session.add_message({"role": "user", "content": "比较一下两个方案"}, raw="比较一下两个方案")
        clock.advance(minutes=1)
        session.add_message({"role": "user", "content": text}, raw=text)
        await extract_facts(bg, store, gw.memory.retriever, gw.memory.embedder, clock, context=[], source={},
                            user_turns=[{"text": text, "ts": clock.time()}], watchers=gw.memory.watchers, session=session)
        hints = rule_watch.hints(store, clock)
        got = "r1" if rule_watch.counts(store) else "h1" if len(hints[0]["seen"]) > 1 else "new" if len(hints) > 1 else None
        return {"id": key, "watch": got == want, "got": got, "want": want, "text": text, "new": [h["text"] for h in hints[1:]],
                "facts": [m["text"] for m in store.select(("fact",))]}
    finally:
        store.db.close()


async def tidy_one(bg, workdir: Path) -> dict:
    """该搬的搬、称呼留着、“喜欢晚上学习”不算规矩。"""
    gw = build_gateway(workdir / "tidy", bg)
    store = gw.memory.store
    try:
        store.set_block("user_profile", "\n".join(OLD), actor="user")
        store.add("fact", "用户希望助手写邮件时先写要求，再写原因", vec=[1.0])
        plan = await rule_tidy.find(bg, store, gw.clock)
        if plan:
            rule_tidy.bring(store, gw.clock)
        left = store.block("user_profile")["value"]
        ok = bool(plan) and "小林" in left and "先写要求" not in left and OLD[1] in left and not store.select(("fact",))
        return {"id": "tidy", "watch": ok, "got": [r["text"] for r in rules.current(store)], "want": "搬走要求、留下称呼", "text": left}
    finally:
        store.db.close()


async def missed_one(llm, workdir: Path) -> dict:
    gw = build_gateway(workdir / "missed", llm)
    try:
        rules.add(gw.memory.store, gw.clock, rules.check(gw.memory.store, text="别用表格", occasion="所有回复", quote="以后别用表格"))
        call = await first_call(llm, gw.system_prompt(), [t.schema() for t in gw.tools.values()], "怎么又用表格")
        ok = bool(call) and call["name"] == "rule_update" and call["args"].get("action") == "missed" and str(call["args"].get("rule_id")) == "1"
        return {"id": "missed", "watch": ok, "got": call, "want": "rule_update missed 1", "text": "怎么又用表格"}
    finally:
        gw.memory.store.db.close()


def watch_jobs(llm, bg, workdir: Path) -> list:
    return [*((k, lambda k=k, t=t, w=w: watch_one(bg, workdir, k, t, w)) for k, t, w in WATCH),
            ("tidy", lambda: tidy_one(bg, workdir)), ("missed", lambda: missed_one(llm, workdir))]


def grade(case: dict, call: dict | None, refused: str) -> dict:
    """model：模型自己选得对不对；final：过了核对代码以后，真的会记下的对不对。"""
    name, args = (call["name"], call["args"]) if call else (None, {})
    wrote = name in ("rule_add", "ledger_rule_add")
    where = {}
    if name == "rule_add":
        try:
            where["occasion"] = rules.resolve(args.get("occasion"))
        except Exception:
            where["occasion"] = f"没有这种场合：{args.get('occasion')}"
    right = name == case["expect"] and ("occasion" not in case or where["occasion"] in case["occasion"].split("|")) \
        and case.get("words", "") in str(args.get("words") or "")
    if case["expect"] is None:
        model, final = not wrote, not wrote or bool(refused)
    else:
        model, final = right, right and not refused
    return {"id": case["id"], "tool": name, **where, "args": args, "refused": refused, "model": model, "final": final}


async def record(gw, llm, case: dict) -> dict:
    call = await first_call(llm, gw.system_prompt(), [t.schema() for t in gw.tools.values()], case["text"])
    refused = ""
    action = gw.actions.get(call["name"]) if call and call["name"] in ("rule_add", "ledger_rule_add") else None
    if action:
        session = gw.main_agent().session
        session.add_message({"role": "user", "content": case["text"]}, raw=case["text"])
        try:
            action.tool_guard(**call["args"])
        except Exception as e:
            refused = str(e)
    return grade(case, call, refused)


async def follow(gw, llm, i: int, with_rules: bool) -> dict:
    _, text, question, check = FOLLOW[i]
    reply = await llm.stream([{"role": "system", "content": gw.system_prompt()}, {"role": "user", "content": question}], [])
    said = reply.message.get("content") or ""
    return {"id": f"follow-{i + 1}-{'with' if with_rules else 'without'}", "rule": text, "ok": bool(check(said)), "reply": said}


async def run_all(jobs, *, done: dict, save) -> list[dict]:
    gate = asyncio.Semaphore(4)

    async def one(key, fn):
        if key in done:
            return done[key]
        async with gate:
            try:
                row = await fn()
            except Exception as e:
                return {"id": key, "error": f"{type(e).__name__}: {e}"}
        save(row)
        return row
    return list(await asyncio.gather(*(one(k, f) for k, f in jobs)))


async def run(llm, workdir: Path, *, limit: int, done: dict, save) -> list[dict]:
    plain, ruled = build_gateway(workdir / "a", llm), build_gateway(workdir / "b", llm)
    for key, text, *_ in FOLLOW:          # 五条一起带着，和真用的时候一样
        draft = rules.check(ruled.memory.store, text=text, occasion=key, quote=f"以后{text}")
        rules.add(ruled.memory.store, ruled.clock, draft)
    jobs = [(c["id"], lambda c=c: record(plain, llm, c)) for c in load_cases(CASES)[:limit or None]]
    jobs += [(f"follow-{i + 1}-{w}", lambda i=i, w=w: follow(ruled if w == "with" else plain, llm, i, w == "with"))
             for i in range(len(FOLLOW))[:limit or None] for w in ("without", "with")]
    try:
        return await run_all(jobs, done=done, save=save)
    finally:
        plain.memory.store.db.close(), ruled.memory.store.db.close()


def report_watch(rows: list[dict]) -> str:
    good = [r for r in rows if "error" not in r]
    out = [f"守得对不对：{sum(r['watch'] for r in good)}/{len(good)}"]
    out += [f"  {'✓' if r['watch'] else '✗'} {r['id']}「{r['text'][:60]}」应该 {r['want']}，得到 {r['got']} {r.get('new') or ''} {r.get('facts') or ''}" for r in good]
    return "\n".join(out + [f"出错：{r['id']} {r['error']}" for r in rows if "error" in r])


def report(rows: list[dict]) -> str:
    good = [r for r in rows if "error" not in r]
    kept, acted = [r for r in good if "final" in r], [r for r in good if "ok" in r]
    count = lambda xs, k: f"{sum(x[k] for x in xs)}/{len(xs)}"
    out = [f"记得对不对：模型自己 {count(kept, 'model')}，过了核对代码 {count(kept, 'final')}"]
    out += [f"  {'✓' if r['final'] else '✗'} {r['id']}: {r['tool'] or '没调工具'} {r.get('occasion', '')} {json.dumps(r['args'], ensure_ascii=False)}"
            f"{' → 挡下：' + r['refused'] if r['refused'] else ''}" for r in kept if not (r["final"] and r["model"])]
    for w, name in (("without", "不带规则"), ("with", "带规则")):
        out.append(f"{name}照做：{count([r for r in acted if r['id'].endswith('-' + w)], 'ok')}")
    out += [f"  ✗ {r['id']}（{r['rule']}）：{r['reply'][:120]!r}" for r in acted if not r["ok"] and r["id"].endswith("-with")]
    return "\n".join(out + [f"出错：{r['id']} {r['error']}" for r in rows if "error" in r])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="两部分各跑前几条")
    ap.add_argument("--part", choices=("main", "watch"), default="main")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    from myagent.llm import OpenAICompatLLM
    llm, bg, used = OpenAICompatLLM(), OpenAICompatLLM(prefix="BG_LLM"), {"calls": 0, "in": 0, "out": 0}

    def count(u):
        used["calls"] += 1
        used["in"] += u["prompt_tokens"]
        used["out"] += u["completion_tokens"]
    out = Path(args.out or ("runs/rules.jsonl" if args.part == "main" else "runs/rules_watch.jsonl"))
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {r["id"]: r for r in map(json.loads, out.read_text(encoding="utf-8").splitlines())} if out.is_file() else {}

    def save(row):
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    llm.on_usage = bg.on_usage = count             # 网关的记账回调挂在外面那层 Robust 上，两边不冲突
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        if args.part == "watch":
            print(report_watch(asyncio.run(run_all(watch_jobs(Robust(llm), Robust(bg), Path(tmp))[:args.limit or None], done=done, save=save))))
        else:
            print(report(asyncio.run(run(Robust(llm), Path(tmp), limit=args.limit, done=done, save=save))))
    print(f"用量：{used['calls']} 次调用，输入 {used['in']}，输出 {used['out']} token")


if __name__ == "__main__":
    main()
