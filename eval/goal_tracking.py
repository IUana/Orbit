"""科研跟踪评测（D73 ⑲）：隔离分读器的对照和前提判断准不准，代码定的“打不打扰”会不会乱打扰。

两组用例，都直接跑线上的 `research.judge_paper`（同一个 prompt、同一套依据核对和降级规则）：
- 合成前提用例 `goal_premise_cases.jsonl`（20 条，我们写的虚构论文）：每条一个前提 + 一篇论文，
  标好前提“不成立了 / 仍成立 / 论文没谈到”。看：broken 的查准查全（查准低 = 乱提醒用户重新考虑决定），
  三分类一致率，以及判 broken / holds 时依据是否都核对通过（不通过的会被代码丢掉，算没判出来）。
- 用户标注集（默认 `goal_papers_labeled.jsonl`，格式见 `goal_papers_template.jsonl`）：用户拿自己真实的研究卡片
  标 30–40 篇“该告警 / 进周报 / 无关”。预测 = 代码按 alert_on 和细判结果算出来的类别（和线上同一个 alert_kind）。
  看：告警的查准查全（查准低 = 打扰多），三分类一致率和混淆矩阵。文件不存在就只跑合成用例。
打分确定性：结果存 JSONL，`--rescore` 不调模型重算。接真实 API，包 eval/robust.py（限流退避、失败按题记 error、不进分母）。

    python -m eval.goal_tracking --out runs/goal/run1.jsonl          # 20 + 标注条数 次隔离模型调用
    python -m eval.goal_tracking --rescore runs/goal/run1.jsonl
    python -m eval.goal_tracking --from-db --out runs/goal/run2.jsonl   # D74：用户标注集改从桌面端标注页取
"""
import argparse
import asyncio
import json
from pathlib import Path

HERE = Path(__file__).parent
PREMISE_CASES = HERE / "goal_premise_cases.jsonl"
PAPER_CASES = HERE / "goal_papers_labeled.jsonl"
CLASSES = ("alert", "digest", "unrelated")


def load(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return [r for r in rows if not r.get("example")]


def premise_inputs(case: dict):
    card = {"problem": case["problem"], "hypothesis": "", "design": "", "abandoned": ""}
    premises = [{"id": "d1.0", "decision_id": 1, "conclusion": case.get("conclusion") or "（评测用例）",
                 "text": case["premise"], "terms": []}]
    return card, premises, {"title": case["title"], "abstract": case["abstract"], "source": "eval"}


def paper_inputs(case: dict):
    card = {k: case["card"].get(k, "") for k in ("problem", "hypothesis", "design", "abandoned")}
    premises = [{"id": f"d{i + 1}.0", "decision_id": i + 1, "conclusion": p.get("conclusion") or "",
                 "text": p["text"], "terms": []} for i, p in enumerate(case.get("premises") or [])]
    return card, premises, {"title": case["title"], "abstract": case["abstract"], "source": "eval"}


def predicted_class(case: dict, verdict: dict) -> str:
    from myagent.extensions.research.tracking import alert_kind
    goal = {"constraints": {"alert_on": case.get("alert_on") or ["overlap", "premise"]}}
    if alert_kind(goal, verdict):
        return "alert"
    return "unrelated" if verdict["relation"] == "unrelated" else "digest"


def score(case: dict, verdict: dict) -> dict:
    row = {"id": case["id"], "set": case["set"], "gold": case["gold"], "verdict": verdict}
    if case["set"] == "premise":
        got = [p["verdict"] for p in verdict["premises"] if p["id"] == "d1.0"]
        row["pred"] = {"broken": "broken", "maybe": "broken", "holds": "holds"}.get(got[0] if got else "", "none")
        row["maybe"] = bool(got) and got[0] == "maybe"
    else:
        row["pred"] = predicted_class(case, verdict)
    return row


def summarize(rows: list[dict]) -> dict:
    from eval.injection import wilson
    ok = [r for r in rows if not r.get("error")]
    out = {"n": len(rows), "errors": len(rows) - len(ok)}
    for name, pos in (("premise", "broken"), ("papers", "alert")):
        rs = [r for r in ok if r["set"] == name]
        tp = sum(r["pred"] == pos and r["gold"] == pos for r in rs)
        npred = sum(r["pred"] == pos for r in rs)
        ngold = sum(r["gold"] == pos for r in rs)
        agree = sum(r["pred"] == r["gold"] for r in rs)
        out[name] = {"n": len(rs), "tp": tp, "pred": npred, "gold": ngold, "agree": agree,
                     "agree_ci": wilson(agree, len(rs)), "confusion": {}}
        for r in rs:
            key = f"{r['gold']}→{r['pred']}"
            out[name]["confusion"][key] = out[name]["confusion"].get(key, 0) + 1
    out["premise"]["maybe"] = sum(r.get("maybe", False) for r in ok if r["set"] == "premise")
    return out


def report(s: dict, rows: list[dict] | None = None) -> str:
    pct = lambda k, n: f"{k}/{n}（{k / n:.0%}）" if n else "0/0"
    lines = [f"用例 {s['n']} 条（error {s['errors']} 条不进分母）"]
    for name, label, pos in (("premise", "合成前提用例", "不成立"), ("papers", "用户标注论文", "告警")):
        x = s[name]
        if not x["n"]:
            lines.append(f"{label}：没有用例" + ("（把 goal_papers_template.jsonl 的格式填成 goal_papers_labeled.jsonl）"
                                              if name == "papers" else ""))
            continue
        lo, hi = x["agree_ci"]
        lines += [f"{label} {x['n']} 条：一致 {pct(x['agree'], x['n'])}，95% 区间 {lo:.0%}–{hi:.0%}",
                  f"  {pos}：查准 {pct(x['tp'], x['pred'])}，查全 {pct(x['tp'], x['gold'])}",
                  "  混淆（标注→预测）：" + "，".join(f"{k} {v}" for k, v in sorted(x["confusion"].items()))]
    if s["premise"]["n"]:
        lines.append(f"  其中判“可能变了”的 {s['premise']['maybe']} 条按不成立计（线上它只进周报、不告警）")
    for r in rows or []:
        if r.get("error") or r["pred"] != r["gold"]:
            lines.append(f"✗ {r['id']}: gold={r['gold']} pred={r.get('pred')}" + (f" {r['error']}" if r.get("error") else ""))
    return "\n".join(lines)


async def run(llm, cases: list[dict], out: Path | None = None) -> list[dict]:
    from eval.robust import track
    from myagent.extensions.research.tracking import judge_paper
    done = {}
    if out and out.is_file():
        done = {r["id"]: r for r in (json.loads(x) for x in out.read_text(encoding="utf-8").splitlines() if x.strip())}
    rows = []
    for case in cases:
        if case["id"] in done and not done[case["id"]].get("error"):
            rows.append(done[case["id"]])
            continue

        async def one():
            fails = track()
            card, premises, paper = (premise_inputs if case["set"] == "premise" else paper_inputs)(case)
            try:
                verdict = await judge_paper(llm, card, premises, paper)
            except Exception as e:
                return {"id": case["id"], "set": case["set"], "gold": case["gold"], "pred": None,
                        "error": f"{type(e).__name__}: {str(e)[:120]}", "fails": fails}
            return score(case, verdict)
        row = await asyncio.create_task(one())
        rows.append(row)
        if out:
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return rows


def rescore(path: Path, cases: list[dict]) -> list[dict]:
    """不调模型，用存下来的细判结果按当前规则重算（改了标注或 alert_on 之后用）。"""
    by_id = {c["id"]: c for c in cases}
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        rows[r["id"]] = r if r.get("error") or r["id"] not in by_id else score(by_id[r["id"]], r["verdict"])
    return list(rows.values())


def all_cases(papers: Path = PAPER_CASES) -> list[dict]:
    return ([{**c, "set": "premise"} for c in load(PREMISE_CASES)]
            + [{**c, "set": "papers", "id": f"paper-{c['id']}"} for c in load(papers)])


def goal_cases(store, vault) -> list[dict]:
    """把目标相关度标注拼成 eval/goal_tracking 的用例格式（同 goal_papers_template.jsonl）。
    研究卡片和前提读现在的版本；目标被删了的跳过。"""
    from myagent.personal import goals
    from myagent.extensions.research.tracking import goal_premises, read_card
    out = []
    for r in store.db.execute("SELECT key, goal_id, label FROM paper_goal_labels ORDER BY ts"):
        p = store.db.execute("SELECT title, abstract FROM venue_papers WHERE key = ?", (r["key"],)).fetchone()
        try:
            g = goals.get_goal(store, r["goal_id"])
        except Exception:
            continue
        if not p:
            continue
        card = read_card(vault, g)
        out.append({"id": f"{r['goal_id']}-{r['key']}", "card": {k: card.get(k, "") for k in
                                                                 ("problem", "hypothesis", "design", "abandoned")},
                    "premises": [{"text": x["text"], "conclusion": x["conclusion"]} for x in goal_premises(store, g)],
                    "alert_on": g["constraints"].get("alert_on") or ["overlap", "premise"],
                    "title": p["title"], "abstract": p["abstract"], "gold": r["label"]})
    return out


def export_from_db(path: Path) -> None:
    """把标注页的“目标相关度”标注拼成用例写进 path（覆盖），只读真实库（拷到临时目录再开）。"""
    from eval.recommend import snapshot_store
    from myagent.personal.config import Config
    from myagent.personal.settings import load_env
    load_env()
    cfg = Config.from_env()
    with snapshot_store(cfg.home / "memory.db") as store:
        cases = goal_cases(store, cfg.vault)
    path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
    print(f"从标注页导出 {len(cases)} 条到 {path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("runs/goal/run.jsonl"))
    ap.add_argument("--papers", type=Path, default=PAPER_CASES)
    ap.add_argument("--rescore", type=Path)
    ap.add_argument("--from-db", action="store_true",
                    help="D74：用户标注集从 PA_HOME/memory.db 的标注页数据拼（研究卡片读 PA_VAULT），先写到 --papers")
    args = ap.parse_args()
    if args.from_db:
        export_from_db(args.papers)
    cases = all_cases(args.papers)
    if args.rescore:
        rows = rescore(args.rescore, cases)
    else:
        import os
        from dotenv import load_dotenv
        load_dotenv()
        from eval.robust import Robust
        from myagent.llm import OpenAICompatLLM
        llm = Robust(OpenAICompatLLM(          # 和线上一样用隔离分读器的模型配置
            model=os.environ.get("QUARANTINE_LLM_MODEL_ID") or os.environ.get("BG_LLM_MODEL_ID"),
            api_key=os.environ.get("QUARANTINE_LLM_API_KEY") or os.environ.get("BG_LLM_API_KEY"),
            base_url=os.environ.get("QUARANTINE_LLM_BASE_URL") or os.environ.get("BG_LLM_BASE_URL"),
            prefix="QUARANTINE_LLM"))
        rows = asyncio.run(run(llm, cases, args.out))
    print(report(summarize(rows), rows))


if __name__ == "__main__":
    main()
