"""学习 / 生活两边的三项评测（D79，取代 D40 的“空间泄漏率”探针：手动空间去掉后不再有“泄漏”这回事）。

用例 space_cases.jsonl（合成，不含真实数据）：用户怎么说、对应的记忆、应该归哪边、以后会怎么问。
1. 分类准确率（--labels，真实模型，每条一次调用）：把“用户怎么说”交给线上的 extract_facts，看标的是不是对的。
2. 主次判断准确率：全部记忆按正确分类入库，每条提问单独看代码判的主边。判“两边都有”算没判错方向，单独计数。
3. 有没有漏掉：该想起的那条记忆有没有进召回；对照是同样 k、不分两边的召回。

    python -m eval.space_sides                    # 离线 HashEmbedder，只验证流程
    python -m eval.space_sides --real             # 真实 embedding（只读 .env 的 EMB_*，不打印）
    python -m eval.space_sides --real --labels    # 再加分类准确率（用后台模型 BG_LLM_*）

用例是手写的、库也小，分数只说明机制工作，不代表真实使用里的准确率；真实使用看指标页的“分类被改率”。
"""
import argparse
import asyncio
import json
import tempfile
from datetime import datetime
from pathlib import Path

from myagent.personal.clock import FakeClock
from myagent.personal.memory.manager import MemoryManager
from myagent.personal.memory.scope import BOTH, GLOBAL, SPACES
from myagent.personal.memory.store import MemoryStore

CASES = Path(__file__).with_name("space_cases.jsonl")
K = 8


class _NoLLM:
    """召回路径不调模型；真被调用就说明回复路径加了模型调用（不变量 6），直接报错。"""
    async def complete(self, *a, **kw):
        raise AssertionError("召回路径不应该调用模型")


class _Cached:
    """提问的向量一次批量算好：每条要召回两遍（分主次、不分），不用重复请求。"""
    def __init__(self, table):
        self.table = table

    async def embed(self, texts):
        return [self.table[t] for t in texts]


def load_cases(path: Path = CASES) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def _embed(embedder, texts: list[str], batch: int = 10) -> list:
    parts = await asyncio.gather(*(embedder.embed(texts[i:i + batch]) for i in range(0, len(texts), batch)))
    return [v for p in parts for v in p]


async def run_recall(embedder, cases: list[dict], workdir: Path, *, min_relevance: float = 0.0) -> list[dict]:
    clock = FakeClock(datetime(2026, 12, 7, 10, 0))
    store = MemoryStore(Path(workdir) / "sides.db", clock)
    vecs = dict(zip([c["memory"] for c in cases], await _embed(embedder, [c["memory"] for c in cases])))
    asked = dict(zip([c["query"] for c in cases], await _embed(embedder, [c["query"] for c in cases])))
    memory = MemoryManager(store, _Cached(asked), _NoLLM(), clock, min_relevance=min_relevance, recall_k=K)
    ids = {c["id"]: store.add("fact", c["memory"], vec=vecs[c["memory"]], space=c["space"]) for c in cases}
    rows = []
    for c in cases:
        try:      # 直接调 retriever：manager.recall 会把失败吞成空块，出错就会被算成“没想起来”
            hits, lead = await memory.retriever.recall(c["query"], k=K, min_relevance=min_relevance)
            flat = await memory.retriever.search(c["query"], k=K, min_relevance=min_relevance, touch=False, log=False)
        except Exception as e:
            rows.append({"id": c["id"], "space": c["space"], "error": repr(e)[:200]})
            continue
        rows.append({"id": c["id"], "space": c["space"], "lead": lead, "recalled": ids[c["id"]] in [h.id for h in hits],
                     "recalled_flat": ids[c["id"]] in [h.id for h in flat], "n": len(hits)})
    store.db.close()
    return rows


async def run_labels(llm, embedder, cases: list[dict], workdir: Path, *, concurrency: int = 10) -> list[dict]:
    from myagent.personal.memory.facts import extract_facts
    from myagent.personal.memory.retrieve import Retriever
    gate = asyncio.Semaphore(concurrency)

    async def one(c):
        async with gate:
            clock = FakeClock(datetime(2026, 12, 7, 10, 0))
            store = MemoryStore(Path(workdir) / f"{c['id']}.db", clock)     # 每条一个空库：互不影响，也省掉比对那次调用
            try:
                await extract_facts(llm, store, Retriever(store, embedder, clock), embedder, clock, context=[],
                                    user_turns=[{"ts": clock.time(), "text": c["say"]}], source={"origin": "owner"})
                got = [m["space"] for m in store.select(("fact",))]
                return {"id": c["id"], "space": c["space"], "got": got}
            except Exception as e:
                return {"id": c["id"], "space": c["space"], "error": repr(e)[:200]}
            finally:
                store.db.close()
    return list(await asyncio.gather(*(one(c) for c in cases)))


def summarize(recall: list[dict], labels: list[dict] | None = None) -> dict:
    ok = [r for r in recall if "error" not in r]
    sided = [r for r in ok if r["space"] in SPACES]              # 通用的没有“该以哪边为主”
    out = {"lead": {"right": sum(r["lead"] == r["space"] for r in sided), "both": sum(r["lead"] == BOTH for r in sided),
                    "n": len(sided)},
           "recalled": {"sides": sum(r["recalled"] for r in ok), "flat": sum(r["recalled_flat"] for r in ok), "n": len(ok)},
           "saved": sum(r["recalled"] and r["lead"] not in (r["space"], BOTH) for r in sided),
           "errors": len(recall) - len(ok)}
    if labels is not None:
        good = [r for r in labels if "error" not in r]
        made = [r for r in good if r["got"]]
        out["labels"] = {"right": sum(set(r["got"]) == {r["space"]} for r in made), "n": len(made), "no_fact": len(good) - len(made),
                         "to_global": sum(GLOBAL in r["got"] and r["space"] != GLOBAL for r in made), "errors": len(labels) - len(good)}
    return out


def report(s: dict) -> str:
    from eval.injection import wilson

    def rate(a, n):
        if not n:
            return "—"
        lo, hi = wilson(a, n)
        return f"{a}/{n}（{a / n:.0%}，95% 区间 {lo:.0%}–{hi:.0%}）"
    lead, rec = s["lead"], s["recalled"]
    lines = ["| 指标 | 结果 |", "|---|---|"]
    if "labels" in s:
        lb = s["labels"]
        lines.append(f"| 自动分类准确率 | {rate(lb['right'], lb['n'])}；没抽出事实 {lb['no_fact']} 条，出错 {lb['errors']} 条 |")
    lines += [f"| 主次判断准确率 | {rate(lead['right'], lead['n'])}；另有 {lead['both']} 条判成两边都有 |",
              f"| 该想起的想起来了（分主次） | {rate(rec['sides'], rec['n'])} |",
              f"| 该想起的想起来了（不分，对照） | {rate(rec['flat'], rec['n'])} |",
              f"| 主次判错但靠次要名额救回来的 | {s['saved']} 条 |",
              f"| 出错（不计入） | {s['errors']} |"]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="学习 / 生活两边：分类、主次、有没有漏")
    ap.add_argument("--real", action="store_true", help="用真实 embedding（读 .env 的 EMB_*）")
    ap.add_argument("--labels", action="store_true", help="再测自动分类（真实后台模型，每条一次调用）")
    ap.add_argument("--only-labels", action="store_true", help="只测自动分类，不测召回（可以和 --real 同时开两个进程跑）")
    ap.add_argument("--out", type=Path, help="把逐条结果写到这个 JSON 文件")
    args = ap.parse_args(argv)
    args.labels = args.labels or args.only_labels
    cases = load_cases()
    if args.real or args.labels:
        from dotenv import load_dotenv
        from eval.robust import Robust
        from myagent.personal.memory.embed import OpenAICompatEmbedder
        load_dotenv()
        embedder, floor = Robust(OpenAICompatEmbedder()), 0.3        # 限流时退避；门槛和线上一致
    else:
        from myagent.personal.memory.embed import HashEmbedder
        embedder, floor = HashEmbedder(), 0.0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        async def go():
            recall = [] if args.only_labels else await run_recall(embedder, cases, Path(tmp), min_relevance=floor)
            labels = None
            if args.labels:
                from myagent.llm import OpenAICompatLLM
                labels = await run_labels(Robust(OpenAICompatLLM(prefix="BG_LLM")), embedder, cases, Path(tmp))
            return recall, labels
        recall, labels = asyncio.run(go())
    s = summarize(recall, labels)
    if args.out:
        args.out.write_text(json.dumps({"summary": s, "recall": recall, "labels": labels}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"embedding：{'真实（EMB_*）' if args.real or args.labels else 'HashEmbedder（离线）'}；用例 {len(cases)} 条，k={K}")
    print(report(s))
    for r in recall:
        if "error" not in r and (not r["recalled"] or (r["space"] in SPACES and r["lead"] != r["space"])):
            print("  主次 / 漏：", r)
    for r in labels or []:
        if "error" in r or set(r["got"]) != {r["space"]}:
            print("  分类：", r)
    return s


if __name__ == "__main__":
    main()
