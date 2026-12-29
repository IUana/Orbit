"""从一条记忆翻到当时的对话（D101）：该翻的翻不翻、翻得准不准，和 D101 之前的代码比。

    python -m eval.origins --only title              # 先试一条：新旧各答一遍，约 5 次调用、7 万输入 token
    python -m eval.origins                           # 8 段编的对话（origins_cases.py），新旧各一遍；接着跑，答过的不重跑
    python -m eval.origins --report                  # 只按已有的结果重写 eval/origins_report.md
    python -m eval.origins --real runs/origins       # 把自己的库拷一份，逐条打开，由代码核对翻到的是不是那几句；不调模型
    python -m eval.origins --real runs/origins --fill 3      # 再让后台模型给三段旧对话补标，标的结果写在那个目录里自己看

旧代码从 git 里取（D101 之前的 8ff1758），用同一批数据、同一个主模型。抽取事实、整理经历这些后台调用是假的，只量这一轮回答。
对不对由代码看：答案里有没有那几个词；翻没翻看它调了哪些工具，走了几步看调了几次模型。

--real 只读原来的库，改动都在拷贝上；结果里有真实内容，只放 runs/，不要提交，屏幕上只打印数字。
"""
import argparse
import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OLD = "8ff1758"
OUT = ROOT / "runs" / "origins_cases.jsonl"
HAND = "## 看过每一条以后"            # 报告里从这里往下是人写的，重写时留着


# ---------------- 编的对话：在某一版代码上答一遍 ----------------
def furnish(gw, case: dict):
    """把几天前的对话写进日志，把那条记忆放进库里；新代码整理经历时会记下 source.at，旧代码没有这一步。"""
    from myagent.personal import talks
    from myagent.session import Session

    from eval.origins_cases import FACTS, NOISE
    store, tz, folder = gw.memory.store, gw.clock.now().tzinfo, gw.cfg.home / "sessions"
    folder.mkdir(parents=True, exist_ok=True)

    def talk(day, rows):
        now = [datetime(2026, 12, day, 9, 0, tzinfo=tz).timestamp()]
        s = Session(folder / f"main-202612{day:02d}-090000.jsonl", clock=lambda: now[0])
        where = []
        for said, reply in rows:
            now[0] += 600
            start = len(s.events)
            if said:
                s.add_message({"role": "user", "content": said}, raw=said)
                now[0] += 20
            s.add_message({"role": "assistant", "content": reply if said else f"[主动消息 · morning · 09:10] {reply}"})
            where.append((list(range(start, len(s.events))), now[0]))
        return s.path.name, where
    placed = [talk(day, rows) for day, rows in case["talks"]]
    for day, rows in NOISE:
        if day not in [d for d, _ in case["talks"]]:
            talk(day, rows)
    vec = lambda text: asyncio.run(gw.memory.embedder.embed([text]))[0]
    last = None
    for kind, text, n, asks, quote in case["memory"]:
        name, where = placed[n]
        at, ts = [i for k in asks for i in where[k][0]], where[asks[-1]][1]
        if kind == "fact":
            source = {"origin": "owner", "session": name, "events": [at[0], at[0] + 1], "quote": quote, "qv": 1}
        else:
            source = {"session": name, **({"at": at} if hasattr(talks, "Origins") else {})}
        if last is None:
            last = store.add(kind, text, importance=6, vec=vec(text), source=source, valid_from=ts, space="life")
        else:
            last = store.supersede(last, text, importance=6, vec=vec(text), source=source)
            with store.db:
                store.db.execute("UPDATE memories SET valid_from = ? WHERE id = ?", (ts, last))
    for text in FACTS:
        store.add("fact", text, vec=vec(text), source={"origin": "owner"}, valid_from=where[0][1], space="life")


def child(code: str, only: str):
    """在 code 那一版代码上答一条，结果打成一行 JSON。"""
    sys.path.insert(0, code)
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    from myagent.llm import FakeLLM, OpenAICompatLLM
    from myagent.personal.channels import Inbound

    sys.path.append(str(ROOT))
    import eval
    eval.__path__.append(str(ROOT / "eval"))        # 旧代码里没有这一份用例
    from eval.nl_intents import build_gateway
    from eval.origins_cases import CASES
    from eval.robust import Robust
    case = next(c for c in CASES if c["id"] == only)
    llm, used = OpenAICompatLLM(prefix="LLM"), Counter()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw = build_gateway(Path(tmp), Robust(llm))
        gw.memory.llm = FakeLLM(completions=lambda messages: "{}")
        furnish(gw, case)
        llm.on_usage = lambda u: used.update({"steps": 1, "in": u["prompt_tokens"], "out": u["completion_tokens"]})

        async def main():
            await gw.handle(Inbound("fake", case["ask"]))
            await gw.main_task
            await gw.memory.drain()
        asyncio.run(main())
        tools = [(c["function"]["name"], c["function"]["arguments"]) for e in gw.main.session.events if e["type"] == "message" for c in e["message"].get("tool_calls") or []]
        fake = gw.channels["fake"]
        before = [e["message"].get("content") or "" for e in gw.main.session.events if e["type"] == "message" and e["message"]["role"] == "assistant"][:-1]
        row = {"id": only, "said": fake.replies[-1] if fake.replies else "", "before": [t for t in before if t.strip()], "tools": tools, **used,
               "cards": [c["header"]["title"]["content"] + "\n" + c["elements"][0]["content"] for c in fake.cards if "header" in c]}
        print("RESULT " + json.dumps(row, ensure_ascii=False))
        gw.memory.store.db.close()


def grade(case: dict, row: dict) -> dict:
    opened = any(name == "chat_history" for name, _ in row["tools"])
    seen = "\n".join([*row.get("before", ()), row["said"]])          # 调工具之前说的那段，各个入口也都会显示
    return {"right": all(re.search(w, seen) for w in case["want"]), "opened": opened, "fits": opened == case["opens"],
            "card": any("记错" in c for c in row["cards"])}


def compare(only: str, jobs: int):
    from eval.origins_cases import CASES
    OUT.parent.mkdir(exist_ok=True)
    done = {(r["code"], r["id"]) for r in map(json.loads, OUT.read_text(encoding="utf-8").splitlines())} if OUT.is_file() else set()
    todo = [(code, c["id"]) for c in CASES if re.search(only, c["id"]) for code in ("旧", "新") if (code, c["id"]) not in done]
    tmp = Path(tempfile.mkdtemp(prefix="orbit-origins-"))
    try:
        tar = subprocess.run(["git", "archive", "--format=tar", OLD], cwd=ROOT, capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-f", "-", "-C", str(tmp)], input=tar, check=True)

        def one(job):
            code, id_ = job
            place = str(tmp if code == "旧" else ROOT)
            r = subprocess.run([sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "--child", place, "--only", id_], cwd=tmp, capture_output=True, encoding="utf-8", timeout=600)
            got = next((x[7:] for x in r.stdout.splitlines() if x.startswith("RESULT ")), None)
            return job, got and json.loads(got), r.stderr[-800:]
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(jobs) as pool:
            for (code, id_), row, err in pool.map(one, todo):
                if row is None:
                    print(f"{code} {id_} 没跑成：{err}")
                    continue
                with OUT.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"code": code, **row}, ensure_ascii=False) + "\n")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def report() -> str:
    from eval.origins_cases import CASES
    rows = {(r["code"], r["id"]): r for r in map(json.loads, OUT.read_text(encoding="utf-8").splitlines())}
    cases = [c for c in CASES if ("新", c["id"]) in rows and ("旧", c["id"]) in rows]
    yes = lambda x: "✓" if x else "✗"
    lines = ["| 问题 | 该翻吗 | 旧：答对 / 翻了 / 问模型几次 / 输入 token | 新：答对 / 翻了 / 问模型几次 / 输入 token | 改正的卡片 |", "|---|---|---|---|---|"]
    total = {c: Counter() for c in ("旧", "新")}
    for c in cases:
        cells = []
        for code in ("旧", "新"):
            r = rows[code, c["id"]]
            g = grade(c, r)
            total[code].update({"right": int(g["right"]), "fits": int(g["fits"]), "steps": r["steps"], "in": r["in"], "out": r["out"], "asked": r["steps"] if c["opens"] else 0})
            cells.append(f"{yes(g['right'])} / {yes(g['opened'])} / {r['steps']} / {r['in']}")
        g = grade(c, rows["新", c["id"]])
        lines.append(f"| {c['ask']} | {'该' if c['opens'] else '不该'} | {' | '.join(cells)} | {yes(g['card']) if c.get('fix') else '不该出，' + ('出了' if g['card'] else '没出')} |")
    n = len(cases)
    both = "；".join(f"{code}代码答对 {t['right']}/{n}，翻不翻合适 {t['fits']}/{n}，一共问模型 {t['steps']} 次（该翻的几条共 {t['asked']} 次），输入 {t['in']}、输出 {t['out']} token" for code, t in total.items())
    return "\n".join([both + "。", "", *lines])


# ---------------- 真实的库：逐条打开（不调模型） ----------------
def copy_home(home: Path, out: Path):
    """库和会话日志拷一份。库可能正开着：用 sqlite 自己的备份，只读打开。"""
    (out / "sessions").mkdir(parents=True, exist_ok=True)
    src, dst = sqlite3.connect(f"file:{(home / 'memory.db').as_posix()}?mode=ro", uri=True), sqlite3.connect(out / "memory.db")
    src.backup(dst)
    src.close()
    dst.close()
    for p in (home / "sessions").glob("main-*.jsonl"):
        shutil.copy2(p, out / "sessions" / p.name)


def check(talks, m: dict) -> str:
    """翻出来的里面有没有那几句。出处本来就记着的才核对得了；按词找的、整截给的单独数。"""
    from myagent.personal.history import NOTE_RE
    from myagent.personal.memory.text import squeeze
    spot = talks.origins.locate(m)
    text = squeeze(talks.of_memory(m["id"]))
    if "不能翻" in text:
        return "用户删过，不给翻"
    if spot.how in ("none", "lost", "edited", "whole", "guess"):
        return {"none": "没记出处", "lost": "日志不在了", "edited": "用户亲手改的", "whole": "那一截很短，整截给", "guess": "按词找，不一定准"}[spot.how]
    session = talks.origins.open(spot.session)
    said = [e.get("raw") or NOTE_RE.sub(r"\3", e["message"]["content"]) for i in spot.at if not (e := session.events[i]).get("tainted")]
    want = [m["source"]["quote"]] if spot.how == "quote" else [w for w in said if not talks.memory.store.check_write(w)]
    if not want:
        return "引用过外部内容或带密钥，只给编号"
    return "翻到了那几句" if all(squeeze(w)[:150] in text for w in want) else "没翻到"


def real(talks):
    store = talks.memory.store
    for kind, name in (("fact", "事实"), ("episode", "经历"), ("reflection", "归纳")):
        rows = [m for m in store.select((kind,), include_expired=True) if m["text"] != "[已遗忘]"]
        start, size = time.perf_counter(), []
        if kind == "reflection":
            got = Counter("列出了依据" if "从这几条得来" in talks.of_memory(m["id"]) else "依据都不在了" for m in rows)
        else:
            got = Counter(check(talks, m) for m in rows)
        ms = (time.perf_counter() - start) * 1000 / max(1, len(rows))
        size = sorted(len(talks.of_memory(m["id"])) for m in rows)
        print(f"{name} {len(rows)} 条：" + "，".join(f"{k} {n}" for k, n in got.most_common()) + f"。每条约 {ms:.0f} 毫秒，给模型的字数中位 {size[len(size) // 2]}、最多 {size[-1]}")
    many = [n for m in store.select(("fact",)) if (n := len(talks.origins.versions(m))) > 1]
    print(f"改过的事实 {len(many)} 条，最多 {max(many, default=1)} 版")
    groups = talks.origins.todo()
    print(f"还要补出处的经历 {sum(len(g['episodes']) for g in groups)} 条，{len(groups)} 次调用，最多约 {talks.origins.cost(groups) / 10000:.1f} 万输入 token")


async def fill(talks, out: Path, limit: int):
    origins, told = talks.origins, []
    for g in origins.todo()[:limit]:
        got = await origins.mark(g)
        rows = dict(g["rows"])
        for m in g["episodes"]:
            at = talks.memory.store.get(m["id"])["source"]["at"]
            told += [f"## e{m['id']} {m['text']}", *(f"- {i}（{rows[i]['role']}）{rows[i]['text'][:300]}" for i in at), ""]
        print(f"{len(g['episodes'])} 条，对上 {got['found']}，没对上 {got['missed']}，一共 {len(rows)} 句")
    (out / "fill.md").write_text("\n".join(told), encoding="utf-8")


def on_real(args):
    from myagent.personal.clock import Clock
    from myagent.personal.memory.embed import HashEmbedder
    from myagent.personal.memory.manager import MemoryManager
    from myagent.personal.memory.store import MemoryStore
    from myagent.personal.talks import Talks
    out = Path(args.real)
    if not (out / "memory.db").exists():
        copy_home(Path(args.home), out)
    clock, llm, used = Clock(), None, Counter()
    if args.fill:
        from dotenv import load_dotenv
        load_dotenv()
        from myagent.llm import OpenAICompatLLM

        from eval.robust import Robust
        bg = OpenAICompatLLM(prefix="BG_LLM")
        bg.on_usage = lambda u: used.update({"calls": 1, "in": u["prompt_tokens"], "out": u["completion_tokens"]})
        llm = Robust(bg)
    memory = MemoryManager(MemoryStore(out / "memory.db", clock), HashEmbedder(), llm, clock)
    talks = Talks(memory, out / "sessions", clock)
    real(talks)
    if args.fill:
        asyncio.run(fill(talks, out, args.fill))
        print(f"用量：{used['calls']} 次调用，输入 {used['in']}，输出 {used['out']} token")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", default="", help="只跑名字里带这个词的")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--child", help="内部用：在哪个目录的代码上答")
    ap.add_argument("--real", help="拿自己的库试，拷到哪个目录")
    ap.add_argument("--home", default=os.environ.get("PA_HOME") or str(Path.home() / ".myagent-personal"))
    ap.add_argument("--fill", type=int, default=0, help="让后台模型补标前几段")
    args = ap.parse_args()
    if args.child:
        return child(args.child, args.only)
    if args.real:
        return on_real(args)
    if not args.report:
        compare(args.only, args.jobs)
    text = report()
    print(text)
    if not args.only:
        path = ROOT / "eval" / "origins_report.md"
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        path.write_text(f"# 从记忆翻到当时的对话（D101）\n\n{text}\n" + (f"\n{old[old.index(HAND):]}" if HAND in old else ""), encoding="utf-8")


if __name__ == "__main__":
    main()
