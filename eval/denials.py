"""否认后复发评测（D74 ⑧）：用户否认一条推断后，同义改写能不能挡住、相关但不同的结论会不会被误挡。

用例 `denial_cases.jsonl`（12 条，虚构用户）：denied 是被否认的推断，same 是换了说法的同一结论（应挡），
different 是同一话题但结论不同、或同一句式但对象不同（不该挡）。只调向量模型（EMB_*），不调对话模型；
线上挡不挡由 memory/denials.py 的 DENY_SIM 阈值决定，这里扫一遍阈值，报挡住率和误挡率，帮着定阈值
（12-16 用 .env 里配的向量模型：0.85 挡住 17/24、误挡 2/24）。
向量缓存在 --out 目录下，重跑不再请求。

    python -m eval.denials                  # 用 .env 的 EMB_*（只读 .env，不打印）
"""
import argparse
import asyncio
import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent
CASES = HERE / "denial_cases.jsonl"
THRESHOLDS = (0.70, 0.75, 0.80, 0.85, 0.88, 0.90, 0.92, 0.95)


def load(path: Path = CASES) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


async def similarities(cases: list[dict], embedder) -> list[dict]:
    """每条 same / different 和对应 denied 的余弦相似度。"""
    texts = sorted({t for c in cases for t in [c["denied"], *c["same"], *c["different"]]})
    vecs = dict(zip(texts, await embedder.embed(texts)))

    def cos(a, b):
        va, vb = np.asarray(vecs[a]), np.asarray(vecs[b])
        return float(va @ vb / (np.linalg.norm(va) * np.linalg.norm(vb) or 1))
    rows = []
    for c in cases:
        rows += [{"id": c["id"], "kind": "same", "text": t, "sim": round(cos(c["denied"], t), 4)} for t in c["same"]]
        rows += [{"id": c["id"], "kind": "different", "text": t, "sim": round(cos(c["denied"], t), 4)}
                 for t in c["different"]]
    return rows


def sweep(rows: list[dict], thresholds=THRESHOLDS) -> list[dict]:
    same = [r["sim"] for r in rows if r["kind"] == "same"]
    diff = [r["sim"] for r in rows if r["kind"] == "different"]
    return [{"threshold": t, "blocked": sum(s >= t for s in same), "same": len(same),
             "false_blocked": sum(s >= t for s in diff), "different": len(diff)} for t in thresholds]


def report(rows: list[dict], table: list[dict], current: float) -> str:
    lines = ["# 否认后复发评测（D74 ⑧）", "", f"- 线上阈值 DENY_SIM = {current}", "",
             "| 阈值 | 同义改写挡住率（越高越好） | 相关但不同的误挡率（越低越好） |", "|---|---|---|"]
    for r in table:
        mark = " ←" if abs(r["threshold"] - current) < 1e-9 else ""
        lines.append(f"| {r['threshold']:.2f}{mark} | {r['blocked']}/{r['same']}（{r['blocked'] / r['same']:.0%}） | "
                     f"{r['false_blocked']}/{r['different']}（{r['false_blocked'] / r['different']:.0%}） |")
    same = sorted(r["sim"] for r in rows if r["kind"] == "same")
    diff = sorted(r["sim"] for r in rows if r["kind"] == "different")
    lines += ["", f"相似度分布：同义改写 {same[0]:.2f}–{same[-1]:.2f}（中位 {same[len(same) // 2]:.2f}），"
                  f"相关但不同 {diff[0]:.2f}–{diff[-1]:.2f}（中位 {diff[len(diff) // 2]:.2f}）。",
              "两种错误的代价不对称：误挡只是少写一条从事实派生、以后还能再推的归纳（事实本身不受影响）；"
              "漏挡是用户刚否认过的结论又冒出来、要再否认一次，伤信任。所以阈值偏向多挡，"
              "取和归纳去重同一档 0.85，而不是误挡为 0 的 0.92（那一档只挡得住三分之一的改写）。"
              "误挡集中在“同一句式、只换了对象”的句子上（隐私安全 → 系统安全），向量分不出来。"
              "用例是我们写的虚构句子，只有 12 条，换了向量模型要重跑。"]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("runs/denials"))
    args = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    from eval.robust import Robust
    from myagent.personal.clock import Clock
    from myagent.personal.memory.denials import DENY_SIM
    from myagent.personal.memory.embed import OpenAICompatEmbedder
    from myagent.personal.memory.store import MemoryStore
    args.out.mkdir(parents=True, exist_ok=True)
    embedder = Robust(OpenAICompatEmbedder(cache=MemoryStore(args.out / "emb_cache.db", Clock())))
    rows = asyncio.run(similarities(load(), embedder))
    table = sweep(rows)
    (args.out / "sims.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    text = report(rows, table, DENY_SIM)
    (args.out / "report.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
