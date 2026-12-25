"""论文推荐离线回放评测（R6 / W8，DESIGN §7“论文推荐”）：keyword vs lexical vs hybrid。

数据只读：从 memory.db（`mode=ro` 打开）取每天早报的候选论文和用户的按钮反馈，不写库。

为什么不是直接算 precision@5：反馈只落在当天推送的 5 篇上（生产排序选出来的），三组排序在“已推送的 5 篇”里
重排，precision@5 恒等。所以改成在**当天全部候选**上重排，只用有标注的论文打分：

- 同日 AUC：同一天的（正例，负例）对里，正例排在负例前面的比例。0.5 = 随机，1 = 全对。主指标。
- 正例进前 5 / 负例进前 5：如果用这组排序推送，被标“待读 / 深读 / 有用”的论文还会不会推出去、被标“不感兴趣 / 无用”的会不会被挡掉。
- 标注内 precision@5：重排后前 5 篇里有标注的那些，正例占多少（分母随排序变，样本少时只作参考）。

防泄漏：回放第 D 天时，画像里用到的反馈只取 D 天 0 点（用户时区）之前的，当天及以后的按钮一律不进画像
（否则“不感兴趣”的 −10 分会直接把被评的那篇压下去）。current_focus、spots、proactive_prefs、sources.toml 用的是
现在的版本（库里没有历史快照），这是剩下的泄漏源，报告里写明。

    python -m eval.recommend                       # 读 PA_HOME/memory.db；hybrid 用 .env 的 EMB_*（只读 .env，不打印）
    python -m eval.recommend --no-hybrid           # 不调 embedding，只比 keyword / lexical
    python -m eval.recommend --labels              # D74：在桌面端标注页的标注集上比五种排序（见 daily/labeling.py）
"""
import argparse
import asyncio
import contextlib
import json
import os
import random
import sqlite3
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

POSITIVE = {"to_read", "deep_read", "useful"}
NEGATIVE = {"not_interested", "useless"}
MODES = ("keyword", "lexical", "hybrid", "vector")
# vector 是诊断列，不是线上模式：只按 compute_interest_vector_scores 的分排，看向量信号本身有没有用。
# 线上 hybrid 把它和词面分直接相加，词面分里每条反馈最多 ±3、历史 200 条累计起来量级远大于向量分，
# 所以 hybrid 的排序几乎等于 lexical；单独看 vector 才能区分“向量没用”和“向量被淹没”。
EMBED_MODES = {"hybrid", "vector"}


# ---------------- 读数据（只读） ----------------
def load_from_db(db_path: Path, tz, home: Path | None = None) -> dict:
    """把回放要用的东西一次读出来，变成纯数据（测试可以直接构造同样的结构）。"""
    from myagent.extensions.papers.config import load_sources_config
    from myagent.personal.profile import parse_proactive_prefs
    from myagent.personal.review_filter import filter_reviewable

    db = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        def item(r):
            d = dict(r)
            raw = d.get("quarantined_json")
            d["quarantined_json"] = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
            return d
        items = {r["id"]: item(r) for r in db.execute("SELECT * FROM items WHERE source = 'arxiv'")}
        briefs = {}
        for r in db.execute("SELECT date, items_json FROM briefs WHERE kind = 'morning' ORDER BY date"):
            data = json.loads(r["items_json"] or "{}")
            rows = data.get("items", []) if isinstance(data, dict) else data
            briefs[r["date"]] = [x["id"] for x in rows if x.get("source") == "arxiv" and x.get("id") in items]
        feedback = []
        for r in db.execute("SELECT f.item_id, f.ts, f.action, i.source, i.title, i.quarantined_json FROM feedback f"
                            " JOIN items i ON i.id = f.item_id ORDER BY f.ts"):
            feedback.append(item(r))

        def block(label):
            r = db.execute("SELECT value FROM core_blocks WHERE label = ?", (label,)).fetchone()
            return r["value"] if r else ""
        spots = filter_reviewable([dict(r) for r in db.execute(
            "SELECT id, title, level, due, importance FROM spots WHERE path IS NOT NULL")])
        weights = {r["source_key"]: float(r["weight"]) for r in db.execute("SELECT source_key, weight FROM source_weights")}
        profile = {"current_focus": block("current_focus"), "spots": spots, "source_weights": weights,
                   "proactive_prefs": parse_proactive_prefs(block("proactive_prefs"))}
    finally:
        db.close()
    keywords = load_sources_config(home)["keywords"] if home else None
    for it in items.values():
        it["fetched_day"] = datetime.fromtimestamp(float(it["fetched_at"] or 0), tz).strftime("%Y-%m-%d")
    return {"items": items, "briefs": briefs, "feedback": feedback, "profile": profile, "keywords": keywords,
            "tz": tz}


def labels(feedback: list[dict]) -> dict[int, int]:
    """每篇论文最后一次按钮决定标签：1 正例、0 负例。"""
    out = {}
    for f in feedback:
        if f.get("source", "arxiv") != "arxiv":
            continue
        if f["action"] in POSITIVE:
            out[f["item_id"]] = 1
        elif f["action"] in NEGATIVE:
            out[f["item_id"]] = 0
    return out


@contextlib.contextmanager
def snapshot_store(db_path: Path):
    """把真实的 memory.db 只读拷一份到临时目录再开 MemoryStore（开库会跑迁移，不能碰原库），用完删掉，
    免得用户的记忆库副本留在 runs/ 里。"""
    from myagent.personal.clock import Clock
    from myagent.personal.memory.store import MemoryStore
    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / "memory.db"
        src = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
        dst = sqlite3.connect(snap)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        store = MemoryStore(snap, Clock())
        try:
            yield store
        finally:
            store.db.close()


def run_labels(db_path: Path, home: Path, embedder, out: Path) -> str:
    """D74 A3：标注集评测。门槛和读表说明都在 labeling.report 里。"""
    from myagent.extensions.papers import labeling
    from myagent.extensions.papers.config import load_sources_config
    with snapshot_store(db_path) as store:
        res = asyncio.run(labeling.evaluate(store, keywords=load_sources_config(home)["keywords"], embedder=embedder))
    text = labeling.report(res)
    from myagent.personal.clock import Clock
    stamp = Clock().now().strftime("%Y%m%d-%H%M%S")
    (out / f"labels-{stamp}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / f"labels-{stamp}.md").write_text(text, encoding="utf-8")
    return text


# ---------------- 回放 ----------------
async def replay(data: dict, *, embedder=None, modes=MODES, positive_only: bool = False) -> list[dict]:
    """逐个早报日重排当天全部候选。返回每（日期，排序方式）一行：有标注论文的名次。"""
    from myagent.extensions.papers.rank import compute_interest_vector_scores, rank_papers_async
    lab = labels(data["feedback"])
    tz, prof = data["tz"], data["profile"]
    pools = {day: {i for i, it in data["items"].items() if it["fetched_day"] == day} | set(pushed)
             for day, pushed in data["briefs"].items()}
    # 每篇有标注的论文只评一次：放在它第一次被点按钮那天（或之前）最近的一份早报里。
    # 同一篇会出现在好几天的候选里，不去重的话一条标注会被数好几遍。
    first_fb = {}
    for f in data["feedback"]:
        d = datetime.fromtimestamp(float(f["ts"]), tz).strftime("%Y-%m-%d")
        first_fb[f["item_id"]] = min(first_fb.get(f["item_id"], d), d)
    eval_day = {}
    for i in lab:
        days = [d for d, pool in pools.items() if i in pool and d <= first_fb.get(i, "9999")]
        if days:
            eval_day[i] = max(days)
    rows = []
    for day in sorted(pools):
        pool_ids = pools[day]
        labeled = [i for i in pool_ids if eval_day.get(i) == day]
        if not labeled:
            continue
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz).timestamp()
        history = [f for f in data["feedback"] if float(f["ts"]) < start]       # 只用当天之前的反馈
        history = sorted(history, key=lambda f: -float(f["ts"]))[:200]          # 和线上 list_feedback 一样：最近 200 条
        if positive_only:   # D63 线上配置：arXiv 时期的负反馈不进画像（这里的标注全是 arXiv 论文）
            history = [f for f in history if f["action"] not in NEGATIVE]
        pool = [data["items"][i] for i in sorted(pool_ids)]
        for mode in modes:
            if mode in EMBED_MODES and embedder is None:
                continue
            if mode == "vector":
                vs = await compute_interest_vector_scores(
                    pool, embedder=embedder, current_focus=prof["current_focus"],
                    proactive_prefs=prof["proactive_prefs"], feedback_rows=history)
                ranked = [pool[k] for k in sorted(range(len(pool)), key=lambda k: -vs[k])]
            else:
                ranked = await rank_papers_async(
                    pool, embedder=embedder if mode == "hybrid" else None, current_focus=prof["current_focus"],
                    spots=prof["spots"], feedback_rows=history, source_weights=prof["source_weights"],
                    security_keywords=data.get("keywords"), proactive_prefs=prof["proactive_prefs"], mode=mode)
            order = [r["id"] for r in ranked]
            pushed = data["briefs"][day]
            rows.append({"day": day, "mode": mode, "pool": len(pool), "history": len(history),
                         "replay": (len(set(order[:len(pushed)]) & set(pushed)), len(pushed)),
                         "labeled": {str(i): {"label": lab[i], "rank": order.index(i) + 1} for i in labeled}})
    return rows


# ---------------- 指标 ----------------
def day_pairs(row: dict) -> tuple[int, int]:
    """(正例排在负例前面的对数, 总对数)。"""
    pos = [v["rank"] for v in row["labeled"].values() if v["label"] == 1]
    neg = [v["rank"] for v in row["labeled"].values() if v["label"] == 0]
    return sum(p < n for p in pos for n in neg), len(pos) * len(neg)


def _metrics(rows: list[dict]) -> dict:
    won = sum(day_pairs(r)[0] for r in rows)
    pairs = sum(day_pairs(r)[1] for r in rows)
    pos = [v for r in rows for v in r["labeled"].values() if v["label"] == 1]
    neg = [v for r in rows for v in r["labeled"].values() if v["label"] == 0]
    top = [v for r in rows for v in r["labeled"].values() if v["rank"] <= 5]
    return {"auc": won / pairs if pairs else None, "pairs": pairs, "days": len(rows),
            "pos_top5": (sum(v["rank"] <= 5 for v in pos), len(pos)),
            "neg_top5": (sum(v["rank"] <= 5 for v in neg), len(neg)),
            "labeled_p5": (sum(v["label"] for v in top), len(top)),
            "replay": (sum(r["replay"][0] for r in rows), sum(r["replay"][1] for r in rows))}


def summarize(rows: list[dict], *, boot: int = 1000, seed: int = 0) -> dict:
    """每种排序的指标；AUC 的区间按“天”做 bootstrap（同一天的论文不独立）。"""
    by = defaultdict(list)
    for r in rows:
        by[r["mode"]].append(r)
    out = {}
    rng = random.Random(seed)
    for mode, rs in by.items():
        m = _metrics(rs)
        samples = []
        for _ in range(boot if m["pairs"] else 0):
            pick = [rs[rng.randrange(len(rs))] for _ in rs]
            won = sum(day_pairs(r)[0] for r in pick)
            n = sum(day_pairs(r)[1] for r in pick)
            if n:
                samples.append(won / n)
        samples.sort()
        m["auc_ci"] = (samples[int(0.025 * len(samples))], samples[int(0.975 * len(samples)) - 1]) if samples else None
        out[mode] = m
    return out


def _frac(x):
    k, n = x
    return f"{k}/{n}（{k / n:.0%}）" if n else "—"


def report(summary: dict, meta: dict) -> str:
    modes = [m for m in MODES if m in summary]
    lines = ["# 论文推荐离线回放（R6）", ""] + [f"- {k}：{v}" for k, v in meta.items()] + [
        "", "| 指标 | " + " | ".join(modes) + " |", "|---|" + "---|" * len(modes)]

    def auc(m):
        s = summary[m]
        if s["auc"] is None:
            return "—"
        ci = f" [{s['auc_ci'][0]:.2f}, {s['auc_ci'][1]:.2f}]" if s["auc_ci"] else ""
        return f"{s['auc']:.2f}{ci}"
    lines += ["| **同日 AUC**（0.5 = 随机） | " + " | ".join(auc(m) for m in modes) + " |",
              "| 正例进前 5（越高越好） | " + " | ".join(_frac(summary[m]["pos_top5"]) for m in modes) + " |",
              "| 负例进前 5（越低越好） | " + " | ".join(_frac(summary[m]["neg_top5"]) for m in modes) + " |",
              "| 标注内 precision@5 | " + " | ".join(_frac(summary[m]["labeled_p5"]) for m in modes) + " |",
              "| 和当时实际推送的重合（选择偏差的大小） | " + " | ".join(_frac(summary[m]["replay"]) for m in modes) + " |",
              "| 参与的天数 / 同日正负对 | " + " | ".join(f"{summary[m]['days']} / {summary[m]['pairs']}" for m in modes) + " |"]
    lines += ["", "读表注意：有标注的论文全是当时线上排序（lexical / hybrid）推出去的，“正例 / 负例进前 5”和“标注内 precision@5”"
              "会偏向和线上排序越像的那组——重合度越高，负例越容易又排回前 5。同日 AUC 只比较同一批被推出去的论文之间的先后，"
              "受这个偏差影响小，所以是主指标；它的区间按天 bootstrap，样本少时很宽，区间重叠就不能说谁更好。",
              "", "vector 列是诊断用的（只按向量兴趣分排），不是线上模式。"]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", help="默认 PA_HOME/memory.db（只读打开）")
    ap.add_argument("--no-hybrid", action="store_true")
    ap.add_argument("--positive-only", action="store_true", help="画像只用正反馈（D63 顶会论文池的线上配置）")
    ap.add_argument("--labels", action="store_true", help="D74：改用标注页的标注集评测五种排序")
    ap.add_argument("--out", default="runs/rec")
    args = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    from myagent.personal.clock import Clock, sched_zone
    home = Path(os.environ.get("PA_HOME", "~/.myagent-personal")).expanduser()
    data = load_from_db(Path(args.db) if args.db else home / "memory.db", sched_zone(), home)
    embedder = None
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if not args.no_hybrid:
        from myagent.personal.memory.embed import OpenAICompatEmbedder
        from myagent.personal.memory.store import MemoryStore
        from eval.robust import Robust
        embedder = Robust(OpenAICompatEmbedder(cache=MemoryStore(out / "emb_cache.db", Clock())))   # 缓存在 runs/ 下，不碰 PA_HOME
    if args.labels:
        print(run_labels(Path(args.db) if args.db else home / "memory.db", home, embedder, out))
        return
    rows = asyncio.run(replay(data, embedder=embedder, positive_only=args.positive_only))
    lab = labels(data["feedback"])
    meta = {"数据": f"{len(data['briefs'])} 份早报，{len(lab)} 篇论文有标注（正例 {sum(lab.values())}，"
                    f"负例 {len(lab) - sum(lab.values())}）",
            "剩余泄漏源": "current_focus / spots / proactive_prefs / sources.toml 用的是现在的版本",
            "画像反馈": "只用正反馈" if args.positive_only else "正负反馈都用"}
    text = report(summarize(rows), meta)
    stamp = Clock().now().strftime("%Y%m%d-%H%M%S")
    (out / f"{stamp}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / f"{stamp}.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
