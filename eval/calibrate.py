"""LongMemEval judge 校准：抽一批已判过的题给人盲标，再算自动判分和人工判分的一致率。

    python -m eval.calibrate sample --n 30      # 从 runs/lme/oracle-*.jsonl 抽题，写 runs/lme/calibration.jsonl
    # 打开 calibration.jsonl，把每行的 "human" 改成 true / false（只看问题、标准答案、系统回答）
    python -m eval.calibrate score              # 一致率、Cohen's κ、误判方向

盲标：自动判分单独存在 calibration_key.json 里，标注文件里没有。
抽样按（系统，自动判分）分层：只抽对的题测不出 judge 放水，只抽错的题测不出 judge 太严。
"""
import argparse
import json
import random
from collections import defaultdict
from pathlib import Path

RUNS = Path("runs/lme")


def sample(results: dict[str, list[dict]], items: dict[str, dict], n: int, seed: int = 0) -> tuple[list[dict], dict]:
    """results: 系统名 → 结果行。返回（标注行，答案键 {key: 自动判分}）。"""
    strata = defaultdict(list)
    for system, rows in sorted(results.items()):
        for r in rows:
            if r.get("correct") is None or r["question_id"] not in items:
                continue
            strata[(system, bool(r["correct"]))].append((system, r))
    rng = random.Random(seed)
    for v in strata.values():
        rng.shuffle(v)
    picked, keys = [], list(sorted(strata))
    while len(picked) < n and any(strata.values()):     # 各层轮流取，保证覆盖
        for k in keys:
            if strata[k] and len(picked) < n:
                picked.append(strata[k].pop())
    rng.shuffle(picked)
    rows, key = [], {}
    for system, r in picked:
        it = items[r["question_id"]]
        k = f"{system}:{r['question_id']}"
        rows.append({"key": k, "question_type": r["question_type"], "question": it["question"],
                     "answer": it["answer"], "hypothesis": r["hypothesis"], "human": None})
        key[k] = bool(r["correct"])
    return rows, key


def score(rows: list[dict], key: dict) -> dict:
    """一致率 + Cohen's κ（扣掉“两边都偏向说对”造成的偶然一致）+ 两个方向的误判数。"""
    pairs = [(key[r["key"]], bool(r["human"])) for r in rows if r.get("human") is not None and r["key"] in key]
    n = len(pairs)
    if not n:
        return {"n": 0}
    agree = sum(a == h for a, h in pairs) / n
    pa, ph = sum(a for a, _ in pairs) / n, sum(h for _, h in pairs) / n
    pe = pa * ph + (1 - pa) * (1 - ph)
    kappa = (agree - pe) / (1 - pe) if pe < 1 else 1.0
    return {"n": n, "agreement": round(agree, 3), "kappa": round(kappa, 3),
            "judge_lenient": sum(a and not h for a, h in pairs),     # judge 判对、人判错
            "judge_strict": sum(h and not a for a, h in pairs)}      # judge 判错、人判对


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["sample", "score"])
    ap.add_argument("--data", default="data/longmemeval_oracle.json")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--dir", type=Path, default=RUNS)
    args = ap.parse_args()
    out, key_path = args.dir / "calibration.jsonl", args.dir / "calibration_key.json"
    if args.cmd == "sample":
        items = {it["question_id"]: it for it in json.loads(Path(args.data).read_text(encoding="utf-8"))}
        results = {}
        for f in sorted(args.dir.glob("oracle-*.jsonl")):
            if f.stem.count(".") == 0:          # 跳过 oracle-ours.rate-limited 这类作废的结果
                results[f.stem.removeprefix("oracle-")] = [json.loads(line) for line in
                                                          f.read_text(encoding="utf-8").splitlines() if line.strip()]
        rows, key = sample(results, items, args.n)
        if out.exists():
            raise SystemExit(f"{out} 已存在（可能已经标了一部分），先改名再重新抽")
        out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        key_path.write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"抽了 {len(rows)} 题（来自 {len(results)} 个系统）→ {out}")
    else:
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
        res = score(rows, json.loads(key_path.read_text(encoding="utf-8")))
        print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
