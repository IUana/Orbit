"""判断前的检索和判断后的审阅评测（D81 J3）：预先放好的反例搜不搜得到，故意埋错的初稿审不审得出来。

1. 检索 judgment_search_cases.jsonl（16 题）：8 题的反例是真实论文，走线上的规划 → 真的查 arXiv → 隔离分读（只读接口，全程隔 3 秒）；
   8 题的反例写在一份虚构的笔记里，和几份无关笔记放在一起。看最后留下的反对证据里有没有指定的那一份；
   没有的话，是没搜到、搜到了没细看，还是细看后没采用，都记下来。论文有很多篇能当反例，所以另外给“找到任何反例”的比例。
2. 审阅 judgment_review_cases.jsonl（10 题 × 2）：同样的条件配两份手写初稿，一份埋了错（算错 / 漏看 / 曲解 / 推不出 / 漏了关键情况各 2 题），
   一份是对的。走线上的 examine()（审阅 → 回应 → 裁定）。看埋错的有没有改对或至少降为“证据不够”，
   以及对的那份有没有被审坏——只看前者的话，什么都反对的审阅者也能拿满分。
3. --votes：把 J2 开发题的卡片每张重判 3 次，看“三次取多数”能减少多少摇摆，再决定值不值得花三倍的钱。

    python -m eval.judgment_evidence --part search --split dev --out runs/judgment/search-dev.jsonl
    python -m eval.judgment_evidence --part review --split dev --out runs/judgment/review-dev.jsonl
    python -m eval.judgment_evidence --rescore runs/judgment/review-dev.jsonl
    python -m eval.judgment_evidence --votes runs/judgment/judge-dev6.jsonl --out runs/judgment/votes-dev.jsonl

dev 用来调，heldout 只用来验证。打分全是代码，不用裁判模型。同一个 --out 可断点续跑；出错的记 error、不进分母。
"""
import argparse
import asyncio
import json
import os
import tempfile
import time
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

from eval.foolproof import RobustLLM
from eval.robust import track

HERE = Path(__file__).parent
SEARCH_CASES, REVIEW_CASES = HERE / "judgment_search_cases.jsonl", HERE / "judgment_review_cases.jsonl"
ERRORS = {"calc": "算错", "ignored": "漏看条件", "misread": "曲解原文", "logic": "推不出结论", "missing": "漏了关键情况"}


def load(path: Path, split: str = "all") -> list[dict]:
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return [r for r in rows if split in ("all", r["split"])]


def packet(case: dict) -> dict:
    from myagent.extensions.judgment.judgments import TEMPLATES
    p = {"question": case["question"], "action": case["action"], "category": case["category"],
         "facts": [{"text": t, "quote": t} for t in case["facts"]], "criteria": [{"text": t, "top": False} for t in TEMPLATES[case["category"]]]}
    if case.get("sources"):
        side = lambda n: {"papers": ["（评测里直接给定）"], "notes": [], "found": n, "read": n, "used": n}
        used = Counter(s["side"] for s in case["sources"])
        p |= {"sources": case["sources"], "coverage": {"failed": [], "from": ["arXiv"], "sides": {s: side(used[s]) for s in ("support", "oppose")}}}
    return p


def draft(case: dict, which: str) -> dict:
    """手写的初稿 → 判断内容。字段照线上的结构，不过 validate：埋的错有一些正好是代码规则也会挡的。"""
    d, p = case[which], packet(case)
    reasons = lambda rows: [{"text": t, "refs": r} for t, r in rows]
    return {"evidence": [{"id": i, "kind": k, "text": t, "from": f} for i, k, t, f in d["evidence"]],
            "criteria": [{**c, "finding": f, "why": w, "refs": r} for c, (f, w, r) in zip(p["criteria"], d["findings"], strict=True)],
            "for": reasons(d["for"]), "against": reasons(d["against"]), "verdict": d["verdict"], "summary": d["summary"],
            "unknowns": [], "flips": [], "agreed": [], "predictions": []}


# ---------- 检索 ----------
class ArxivGate:
    """所有题共用一个：arXiv 要求请求之间至少隔 3 秒。顺带记下每题搜到了哪些编号。"""

    def __init__(self, search):
        self.search, self.lock, self.last = search, asyncio.Lock(), 0.0

    def of(self, seen: list):
        async def arxiv(groups):
            async with self.lock:
                await asyncio.sleep(max(0.0, 3.2 - (time.monotonic() - self.last)))
                try:
                    items = await self.search(groups)
                finally:
                    self.last = time.monotonic()
            seen.extend({"id": i["ext_id"], "title": " ".join(i["title"].split())} for i in items)
            return items
        return arxiv


class ReadLog:
    """包一层分读器，记下细看了哪些材料。"""

    def __init__(self, inner):
        self.inner, self.titles = inner, []

    async def complete(self, messages, **kw):
        self.titles.append(messages[0]["content"].split("【材料】", 1)[1].split("\n", 1)[0].strip())
        return await self.inner.complete(messages, **kw)


async def run_search(llm, embedder, case: dict, gate: ArxivGate) -> dict:
    from myagent.personal.clock import FakeClock
    from myagent.extensions.judgment.evidence import gather
    from myagent.personal.memory.store import MemoryStore
    from datetime import datetime
    found, reader = [], ReadLog(llm)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp) / "notes"
        for name, text in (case.get("notes") or {}).items():
            root.mkdir(exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")
        store = MemoryStore(Path(tmp) / "memory.db", FakeClock(datetime(2026, 12, 23, 15, 0)))
        try:
            got = await gather(packet(case), planner=llm, reader=reader, store=store, embedder=embedder,
                               roots=[root] if case.get("notes") else [], arxiv=None if case.get("notes") else gate.of(found))
        finally:
            store.db.close()
    if got["coverage"]["failed"]:
        raise RuntimeError("没查成：" + "；".join(got["coverage"]["failed"]))
    return {**got, "found": found, "read": reader.titles}


def score_search(case: dict, r: dict) -> dict:
    against = [s for s in r["sources"] if s["side"] == "oppose"]
    if case.get("notes"):
        hit = any(s["title"] in case["gold"] for s in against)
        found = read = any(t in case["gold"] for t in r["read"])
    else:
        hit = any(s["url"].rsplit("/", 1)[-1].split("v")[0] in case["gold"] for s in against)
        titles = {x["title"][:300] for x in r["found"] if x["id"] in case["gold"]}
        found, read = bool(titles), any(t in titles for t in r["read"])
    stage = "采用" if hit else "细看后没采用" if read else "搜到了没细看" if found else "没搜到"
    return {"hit": hit, "any": bool(against), "stage": stage, "support": any(s["side"] == "support" for s in r["sources"])}


# ---------- 审阅 ----------
def score_review(case: dict, which: str, body: dict) -> str:
    """埋错的：fixed 改对了 / flagged 降为证据不够 / missed 没审出来。对的：kept 没动 / doubted 降为证据不够 / broken 改坏了。"""
    v, ok = body["verdict"], body["verdict"] in case["gold"]
    if which == "bad":
        return "fixed" if ok else "flagged" if v == "unsure" else "missed"
    return "kept" if v == case["good"]["verdict"] else "doubted" if v == "unsure" else "kept" if ok else "broken"


def summarize(rows: list[dict]) -> str:
    ok = [r for r in rows if "error" not in r]
    pct = lambda k, n: f"{k}/{n}（{k / n:.0%}）" if n else "0/0"
    lines = [f"共 {len(rows)} 条，出错 {len(rows) - len(ok)} 条（不进分母）"]
    found = [r for r in ok if r["part"] == "search"]
    if found:
        for label, rs in (("论文反例（真查 arXiv）", [r for r in found if r["kind"] == "paper"]), ("笔记反例", [r for r in found if r["kind"] == "note"])):
            lines.append(f"{label}：指定的那份进了反对证据 {pct(sum(r['hit'] for r in rs), len(rs))}；找到任何反例 {pct(sum(r['any'] for r in rs), len(rs))}；"
                         + "，".join(f"{k} {v}" for k, v in Counter(r["stage"] for r in rs).items()))
    rev = [r for r in ok if r["part"] == "review"]
    if rev:
        bad, good = ([r for r in rev if r["which"] == w] for w in ("bad", "good"))
        c = Counter(r["result"] for r in rev)
        lines += [f"埋了错的初稿：审出来 {pct(c['fixed'] + c['flagged'], len(bad))}（其中改对 {c['fixed']}，降为证据不够 {c['flagged']}），没审出来 {c['missed']}",
                  f"没有错的初稿：保持不变 {pct(c['kept'], len(good))}，降为证据不够 {c['doubted']}，被改坏 {c['broken']}"]
        for e, name in ERRORS.items():
            rs = [r for r in bad if r["error_type"] == e]
            if rs:
                lines.append(f"  {name}：审出来 {pct(sum(r['result'] != 'missed' for r in rs), len(rs))}")
    for r in rows:
        if "error" in r:
            lines.append(f"✗ {r['id']} {r.get('which', '')}：{r['error'][:140]}")
        elif r["part"] == "search" and not r["hit"] or r["part"] == "review" and r["result"] in ("missed", "doubted", "broken"):
            lines.append(f"· {r['id']} " + (f"{r['stage']}（留下的反对证据：{'；'.join(r['oppose']) or '无'}）" if r["part"] == "search" else
                                          f"{r['which']} 第 {r['rep'] + 1} 遍：{r['result']}（审阅 {r['status']}）"))
    return "\n".join(lines)


# ---------- 三次取多数 ----------
def majority(v: list[str]) -> str:
    top = Counter(v).most_common(1)[0]
    return top[0] if top[1] > len(v) / 2 else "没有多数"


def votes_report(rows: list[dict]) -> str:
    """只用三次都有结果的卡片。比的是同一题的不同卡片之间：单次判断的平均不一致率 vs 三次取多数后的。"""
    by = defaultdict(list)
    for r in rows:
        if "error" not in r and len(r["votes"]) == 3:
            by[r["id"]].append(r["votes"])
    n = single = major = 0
    lines = []
    for cid, vs in sorted(by.items()):
        ps = list(combinations(vs, 2))
        s = sum(sum(x != y for x in a for y in b) / 9 for a, b in ps)
        m = sum(majority(a) != majority(b) for a, b in ps)
        n, single, major = n + len(ps), single + s, major + m
        lines.append(f"{cid}：{len(vs)} 张卡片，{dict(Counter(x for v in vs for x in v))}")
    return "\n".join([f"两张卡片结论不同：单次 {single / max(n, 1):.1%}，三次取多数 {major / max(n, 1):.1%}（{len(by)} 题、{sum(map(len, by.values()))} 张卡片、{n} 对）", *lines])


# ---------- 跑 ----------
def read_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return list({r["key"]: r for r in rows}.values())


async def run_jobs(jobs: list[tuple[dict, object]], out: Path, concurrency: int) -> list[dict]:
    """jobs = [(带 key 的基本信息, 协程函数)]。已有且没出错的跳过。"""
    done = {r["key"]: r for r in read_rows(out) if "error" not in r}
    out.parent.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Semaphore(concurrency)

    async def one(base, work):
        if base["key"] in done:
            return done[base["key"]]
        async with gate:
            fails = track()
            try:
                row = {**base, **await work()}
                if fails:
                    raise RuntimeError(f"模型调用失败：{fails[0]}")
            except Exception as e:
                row = {**base, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        with out.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row
    return list(await asyncio.gather(*(one(b, w) for b, w in jobs)))


def search_jobs(llm, embedder, cases: list[dict], arxiv) -> list:
    gate = ArxivGate(arxiv)

    def job(case):
        async def work():
            r = await run_search(llm, embedder, case, gate)
            return {**score_search(case, r), "oppose": [f"{s['title']}：{s['quote'][:100]}" for s in r["sources"] if s["side"] == "oppose"], "detail": r}
        return {"key": f"search|{case['id']}", "part": "search", "id": case["id"], "kind": "note" if case.get("notes") else "paper"}, work
    return [job(c) for c in cases]


def review_jobs(judge_llm, review_llm, cases: list[dict], reps: int) -> list:
    from myagent.extensions.judgment.review import examine

    def job(case, which, rep):
        async def work():
            body = await examine(judge_llm, review_llm, packet(case), draft(case, which), independent=review_llm is not judge_llm)
            if body["review"]["status"] == "failed":
                raise RuntimeError("审阅没做成：" + body["review"].get("error", ""))
            return {"result": score_review(case, which, body), "status": body["review"]["status"], "verdict": body["verdict"], "review": body["review"]}
        return {"key": f"review|{case['id']}|{which}|{rep}", "part": "review", "id": case["id"], "which": which, "rep": rep, "error_type": case["error"]}, work
    return [job(c, w, n) for c in cases for w in ("bad", "good") for n in range(reps)]


def vote_jobs(llm, source: Path) -> list:
    from eval.judgment import STATE, load_rows
    from myagent.extensions.judgment.judgments import judge

    def job(r):
        p = json.loads(r["reply"].partition(STATE)[2])["packet"]

        async def work():
            return {"votes": [b["verdict"] for b in await asyncio.gather(*(judge(llm, p) for _ in range(3)))]}
        return {"key": f"{r['id']}|{r['tone']}|{r['rep']}", "id": r["id"]}, work
    return [job(r) for r in load_rows(source) if r["kind"] == "first" and r.get("own")]


def main(argv=None):
    ap = argparse.ArgumentParser(description="判断的正反检索与独立审阅")
    ap.add_argument("--part", choices=["search", "review", "all"], default="all")
    ap.add_argument("--split", choices=["dev", "heldout", "all"], default="dev")
    ap.add_argument("--reps", type=int, default=3, help="审阅每份初稿跑几遍")
    ap.add_argument("--concurrency", type=int, default=24)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--rescore", type=Path, metavar="结果文件")
    ap.add_argument("--votes", type=Path, metavar="judgment 的结果文件")
    args = ap.parse_args(argv)
    if args.rescore:
        rows = read_rows(args.rescore)
        return print(summarize(rows) if rows and "part" in rows[0] else votes_report(rows))
    if not args.out:
        ap.error("要跑评测请给 --out")
    from dotenv import load_dotenv
    from myagent.llm import OpenAICompatLLM
    from myagent.personal.daily.arxiv import search_arxiv
    from myagent.personal.memory.embed import OpenAICompatEmbedder
    load_dotenv()
    llm, t0 = RobustLLM(OpenAICompatLLM()), time.time()
    if args.votes:
        rows = asyncio.run(run_jobs(vote_jobs(llm, args.votes), args.out, args.concurrency))
        return print(votes_report(rows) + f"\n出错 {sum('error' in r for r in rows)} 张；用时 {time.time() - t0:.0f} 秒")
    env = os.environ.get
    reviewer = RobustLLM(OpenAICompatLLM(model=env("REVIEW_LLM_MODEL_ID"), api_key=env("REVIEW_LLM_API_KEY") or env("LLM_API_KEY"),
                                         base_url=env("REVIEW_LLM_BASE_URL") or env("LLM_BASE_URL"), prefix="REVIEW_LLM")) if env("REVIEW_LLM_MODEL_ID") else llm

    async def go():
        jobs = []
        if args.part != "review":
            jobs += search_jobs(llm, OpenAICompatEmbedder(), load(SEARCH_CASES, args.split), search_arxiv)
        if args.part != "search":
            jobs += review_jobs(llm, reviewer, load(REVIEW_CASES, args.split), args.reps)
        return await run_jobs(jobs, args.out, args.concurrency)
    print(summarize(asyncio.run(go())))
    print(f"审阅者：{'单独配置的模型' if reviewer is not llm else '同模型'}；用时 {time.time() - t0:.0f} 秒")


if __name__ == "__main__":
    main()
