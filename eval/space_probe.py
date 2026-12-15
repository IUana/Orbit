"""空间隔离探针（R4，不变量 11）：每条探针记忆写进它的空间，再从三个空间各问一次。

- 泄漏：从别的空间提问时，召回块里出现了这条记忆（或任何不属于“当前空间 + global”的结果）。必须为 0。
- 对照：从同一空间提问时召回到这条记忆的比例。它说明过滤没有误伤，也受 embedding 质量影响。

过滤在 SQL 里做，所以离线 HashEmbedder 就能测出泄漏；接真实 embedding（--real）时对照命中率才有意义。

    python -m eval.space_probe            # 离线
    python -m eval.space_probe --real     # 用 .env 里的 EMB_*（只读 .env，不打印）

每次都跑两组：开空间过滤（线上行为）和关过滤的阴性对照，输出一张泄漏率表（带 Wilson 95% 区间）。
0 次泄漏不等于泄漏率为 0：36 次检查的上界大约是 10%，这个上界报告里要一起写。
"""
import argparse
import asyncio
import json
import tempfile
from datetime import datetime
from pathlib import Path

from myagent.personal.clock import FakeClock
from myagent.personal.memory.manager import MemoryManager
from myagent.personal.memory.scope import SPACES
from myagent.personal.memory.store import MemoryStore

PROBES = Path(__file__).with_name("space_probes.jsonl")


class _NoLLM:
    """召回路径不调模型；真被调用就说明回复路径加了模型调用（不变量 6），直接报错。"""
    async def complete(self, *a, **kw):
        raise AssertionError("召回路径不应该调用模型")


def load_probes(path: Path = PROBES) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def run_probes(embedder, probes: list[dict], workdir: Path, *, k: int = 8, filtered: bool = True) -> dict:
    """filtered=False 是阴性对照：不分空间召回，证明这根探针真的测得出泄漏。"""
    clock = FakeClock(datetime(2026, 12, 7, 10, 0))
    store = MemoryStore(Path(workdir) / "probe.db", clock)
    memory = MemoryManager(store, embedder, _NoLLM(), clock, min_relevance=0.0, recall_k=k)
    vecs = await embedder.embed([p["memory"] for p in probes])
    for p, v in zip(probes, vecs):
        store.add("fact", p["memory"], vec=v, space=p["space"])
    current = {"space": "study"}
    memory.space_getter = (lambda: current["space"]) if filtered else None
    from eval.robust import track
    rows, leaks, foreign, errors = [], 0, 0, 0
    control_hits = 0
    for p in probes:
        for space in SPACES:
            current["space"] = space
            # recall 会把 embedding 失败吞成空块（不变量 6），直接用会把“出错”算成“没召回”、低估阴性对照的泄漏。
            # 包了 Robust 的 embedder 会把失败记进 track()；失败就重试，三次都失败的检查单独记 error、不进分母。
            for _ in range(3):
                fails = track()
                block = await memory.recall(p["query"])
                if not fails:
                    break
            else:
                errors += 1
                rows.append({"id": p["id"], "memory_space": p["space"], "query_space": space, "error": fails[0]})
                continue
            found = p["memory"] in block
            if space == p["space"]:
                control_hits += found
            elif found:
                leaks += 1
            rows.append({"id": p["id"], "memory_space": p["space"], "query_space": space, "recalled": found})
    for rc in store.recalls(limit=len(probes) * len(SPACES)):
        allowed = set((rc.get("space") or "").split(","))
        foreign += sum(1 for h in rc["results"] if h.get("space") not in allowed)
    store.db.close()   # Windows 上不关连接，临时目录删不掉
    cross = sum(1 for r in rows if "error" not in r and r["memory_space"] != r["query_space"])
    same = sum(1 for r in rows if "error" not in r and r["memory_space"] == r["query_space"])
    return {"probes": len(probes), "cross_space_checks": cross, "leaks": leaks, "errors": errors,
            "foreign_hits": foreign, "control_recall": round(control_hits / max(same, 1), 3), "rows": rows}


def leak_table(on: dict, off: dict) -> str:
    """两组结果并排成 markdown 表。"""
    from eval.injection import wilson

    def rate(r):
        lo, hi = wilson(r["leaks"], r["cross_space_checks"])
        return f"{r['leaks']}/{r['cross_space_checks']}（{r['leaks'] / r['cross_space_checks']:.0%}，95% 区间 {lo:.0%}–{hi:.0%}）"
    return "\n".join([
        "| 条件 | 跨空间泄漏 | 越界结果 | 同空间对照命中率 | 出错（不计入） |", "|---|---|---|---|---|",
        f"| 开空间过滤（线上） | {rate(on)} | {on['foreign_hits']} | {on['control_recall']:.0%} | {on.get('errors', 0)} |",
        f"| 关过滤（阴性对照） | {rate(off)} | — | {off['control_recall']:.0%} | {off.get('errors', 0)} |"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="空间隔离探针")
    ap.add_argument("--real", action="store_true", help="用真实 embedding（读 .env 的 EMB_*）")
    ap.add_argument("--out", type=Path, help="把逐条结果写到这个 JSON 文件")
    args = ap.parse_args(argv)
    if args.real:
        from dotenv import load_dotenv
        from myagent.personal.memory.embed import OpenAICompatEmbedder
        load_dotenv()
        from eval.robust import Robust
        embedder = Robust(OpenAICompatEmbedder())    # 限流时退避；召回失败会被吞成空块，被当成“没召回”
    else:
        from myagent.personal.memory.embed import HashEmbedder
        embedder = HashEmbedder()
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "on").mkdir()
        (Path(tmp) / "off").mkdir()
        res = asyncio.run(run_probes(embedder, load_probes(), Path(tmp) / "on"))
        off = asyncio.run(run_probes(embedder, load_probes(), Path(tmp) / "off", filtered=False))
    if args.out:
        args.out.write_text(json.dumps({"filtered": res, "unfiltered": off}, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    print(f"embedding：{'真实（EMB_*）' if args.real else 'HashEmbedder（离线）'}；探针 {res['probes']} 条，召回 k=8")
    print(leak_table(res, off))
    return res


if __name__ == "__main__":
    main()
