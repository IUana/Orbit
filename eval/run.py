"""评测入口。

    # 先用 oracle 版（只含证据会话，便宜）调通，再换 S 版跑正式结果
    python -m eval.run --data data/longmemeval_oracle.json --n-per-type 15 --system ours --out runs/oracle-ours.jsonl
    python -m eval.run --data data/longmemeval_s_cleaned.json --n-per-type 15 --system ours-no_episodes --out runs/s-noep.jsonl
    # 中文场景集（格式见 eval/zh_cases.jsonl）
    python -m eval.run --data eval/zh_cases.jsonl --lang zh --system ours --out runs/zh-ours.jsonl

输出 jsonl 的每一行带 question_id 和 hypothesis，也能直接喂给 LongMemEval 官方的 evaluate_qa.py。
每道题用一个全新的记忆库，并发数用 --concurrency 控制。
单题出错（网关偶发空响应、超时）只记 error、不计入正确率分母；每题跑完立即追加写进 --out，中途停掉也不丢，同一个 --out 再跑一次会跳过已有结果、只补没跑完的题。
模型和 embedding 都包了 eval.robust.Robust：限流退避重试；ours 后台记忆任务里被吞掉的失败也按题记账，有失败的题记 error。
"""
import argparse
import asyncio
import json
import random
from collections import defaultdict
from pathlib import Path

from .judge import judge
from .robust import Robust, track
from .systems import build, dump_jsonl, parse_date


def load(path: Path, n_per_type: int | None, seed=0) -> list[dict]:
    """LongMemEval 是一个 JSON 数组；中文场景集是 jsonl，字段名保持一致。按题型分层抽样。"""
    text = path.read_text(encoding="utf-8")
    items = json.loads(text) if text.lstrip().startswith("[") else [json.loads(l) for l in text.splitlines() if l.strip()]
    if not n_per_type:
        return items
    by_type = defaultdict(list)
    for it in items:
        by_type["abstention" if it["question_id"].endswith("_abs") else it["question_type"]].append(it)
    rng = random.Random(seed)
    return [x for group in by_type.values() for x in rng.sample(group, min(n_per_type, len(group)))]


async def run_one(item, system_name, llm, judge_llm, embedder, lang, sem) -> dict:
    qtype = "abstention" if item["question_id"].endswith("_abs") else item["question_type"]
    async with sem:
        fails = track()     # 这一题（含后台记忆任务）里最终失败的模型 / embedding 调用
        system = build(system_name, llm, embedder)
        try:
            sessions = sorted(zip(item["haystack_dates"], item["haystack_sessions"]), key=lambda x: parse_date(x[0]))
            for date, turns in sessions:
                await system.ingest(turns, parse_date(date))
            hyp = await system.answer(item["question"], parse_date(item["question_date"]))
            ok = await judge(judge_llm, item["question_type"], item["question"], item["answer"], hyp,
                             abstention=item["question_id"].endswith("_abs"), lang=lang)
            if fails:       # 异常被记忆管线吞了，但记忆不完整，这题的对错不算数
                raise RuntimeError(f"{len(fails)} 次调用失败（被记忆管线吞掉）：{fails[0]}")
        except Exception as e:      # 单题失败不拖垮整次评测
            print(f"! {item['question_id']} [{qtype}] {type(e).__name__}: {str(e)[:120]}", flush=True)
            return {"question_id": item["question_id"], "question_type": qtype, "hypothesis": "", "correct": None,
                    "error": f"{type(e).__name__}: {str(e)[:300]}"}
        finally:
            if hasattr(system, "close"):
                system.close()
        print(f"{'✓' if ok else '✗'} {item['question_id']} [{qtype}]", flush=True)
        return {"question_id": item["question_id"], "question_type": qtype, "hypothesis": hyp, "correct": ok}


def report(rows) -> str:
    errors = sum(1 for r in rows if r.get("correct") is None)
    rows = [r for r in rows if r.get("correct") is not None]
    by = defaultdict(list)
    for r in rows:
        by[r["question_type"]].append(r["correct"])
    lines = [f"{t:<28} {sum(v) / len(v):6.1%}  (n={len(v)})" for t, v in sorted(by.items())]
    total = [r["correct"] for r in rows]
    return "\n".join(lines + [f"{'overall':<28} {sum(total) / max(len(total), 1):6.1%}  (n={len(total)})"]
                     + ([f"出错 {errors} 题（不计入分母，重跑同一个 --out 会补上）"] if errors else []))


async def main_async(args):
    from myagent.llm import OpenAICompatLLM
    from myagent.personal.clock import Clock
    from myagent.personal.memory.embed import OpenAICompatEmbedder
    from myagent.personal.memory.store import MemoryStore
    items = load(Path(args.data), args.n_per_type, args.seed)
    llm = Robust(OpenAICompatLLM(prefix="BG_LLM"))
    judge_llm = Robust(OpenAICompatLLM(prefix="JUDGE_LLM"))   # 没配 JUDGE_LLM_* 时回退到 LLM_*
    # LongMemEval 不同题目共用大量填充会话：embedding 缓存放在题目之外，跨题共享，能省掉大部分 embedding 调用
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    cache = MemoryStore(Path(args.out).parent / "emb_cache.db", Clock())
    embedder = Robust(OpenAICompatEmbedder(cache=cache))
    sem = asyncio.Semaphore(args.concurrency)
    out = Path(args.out)
    done = {}
    if out.is_file():     # 断点续跑：已经有结论的题不再跑（同一题出现多次时以最后一次有结论的为准）
        for line in out.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if r.get("correct") is not None:
                    done[r["question_id"]] = r
    todo = [it for it in items if it["question_id"] not in done]
    print(f"{args.system}：共 {len(items)} 题，已有 {len(items) - len(todo)} 题，这次跑 {len(todo)} 题", flush=True)
    lock = asyncio.Lock()

    async def run_and_save(it):
        # 每题跑完立即追加一行：S 版一题要几十分钟，以前只在全部跑完时才写文件，中途停掉就全丢了（12-13）
        row = await run_one(it, args.system, llm, judge_llm, embedder, args.lang, sem)
        async with lock:
            with out.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row
    rows = await asyncio.gather(*(run_and_save(it) for it in todo))
    wanted = {it["question_id"] for it in items}
    rows = [r for qid, r in done.items() if qid in wanted] + list(rows)
    dump_jsonl(out, rows)     # 收尾时整理成每题一行
    print(report(rows))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--system", default="ours")
    ap.add_argument("--n-per-type", type=int, default=None)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--lang", default="en", choices=["en", "zh"])
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()