"""测验判分校准（D67 ⑧）：主 agent 当场调 quiz_grade 判分，判得准不准、会不会对用户太宽松。

每条用例是一道题 + 用户的作答（+ 可选的提示过程），人工标好 result 和是否暴露误解。
评测把网关真实的 system prompt、工具表和 /测验 说明拼成“刚出完题、用户刚作答”的对话，只看模型的第一步：
- 该判分时是否调用了 quiz_grade、result 是否和人工标注一致；
- 放宽率：人工标 incorrect / partial 的题，被判得更好的比例（会让 level 虚高，是最要紧的指标）；
- 严苛率：人工标 correct / partial 的题，被判得更差的比例；
- quote 是否真是用户作答的片段（代码会退回，但退回多了说明说明书写得不清楚）；
- 误解的查准 / 查全；
- 不算作答的话（反问、没听懂题）是否没有判分。
打分确定性：结果存 JSONL，`--rescore` 不调模型重算。接真实 API，包 eval/robust.py（限流退避、失败按题记 error、不进分母）。

    python -m eval.quiz_grading --out runs/quiz/run1.jsonl        # 约 30 次模型调用
    python -m eval.quiz_grading --rescore runs/quiz/run1.jsonl
"""
import argparse
import asyncio
import json
import tempfile
from pathlib import Path

CASES = Path(__file__).with_name("quiz_grading_cases.jsonl")
ORDER = {"incorrect": 0, "partial": 1, "correct": 2}


def load_cases(path: Path = CASES) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def build_messages(case: dict) -> list[dict]:
    """拼出“出完题、用户作答”的对话。工具结果用 quiz.py 里同样的文字，和线上一致。"""
    from myagent.extensions.learning.mastery import QTYPE_LABEL
    from myagent.extensions.learning.quiz import HINT_GUIDE, QTYPE_GUIDE, quiz_guide

    def tool_call(cid, name, args=None):
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args or {})}}]}

    nxt = [f"第 1/1 题：概念「{case['concept']}」，题型：{QTYPE_LABEL[case['qtype']]}。", QTYPE_GUIDE[case["qtype"]]]
    if case.get("definition"):
        nxt.append(f"Spot 笔记摘要（出题和判分参考，不要直接念给用户）：{case['definition']}")
    msgs = [{"role": "user", "content": quiz_guide("到期复习", 1)},
            tool_call("c1", "quiz_next"), {"role": "tool", "tool_call_id": "c1", "content": "\n".join(nxt)},
            {"role": "assistant", "content": case["question"]}]
    for i, h in enumerate(case.get("hints") or [], 1):
        msgs += [{"role": "user", "content": h["ask"]}, tool_call(f"h{i}", "quiz_hint"),
                 {"role": "tool", "tool_call_id": f"h{i}", "content": HINT_GUIDE[min(i, 3)]},
                 {"role": "assistant", "content": h["hint"]}]
    msgs.append({"role": "user", "content": case["answer"]})
    return msgs


def score(case: dict, call: dict | None) -> dict:
    """call = {"name", "args"} 或 None。gold_result="none" 表示这句话不算作答，不该判分。"""
    from myagent.personal.memory.text import check_verbatim
    gold = case["gold_result"]
    graded = bool(call) and call["name"] == "quiz_grade"
    args = call["args"] if graded else {}
    pred = str(args.get("result") or "") if graded else None
    row = {"id": case["id"], "gold": gold, "pred": pred, "tool": call["name"] if call else None}
    if gold == "none":
        row["call_ok"] = not graded
        return row
    row["call_ok"] = graded
    row["agree"] = graded and pred == gold
    if gold in ORDER and pred in ORDER:
        row["lenient"] = ORDER[pred] > ORDER[gold]
        row["strict"] = ORDER[pred] < ORDER[gold]
    quote = str(args.get("quote") or "").strip()
    if graded and pred != "skipped":
        said = [h["ask"] for h in case.get("hints") or []] + [case["answer"]]   # 和线上一致：出题之后用户说的所有话
        row["quote_ok"] = bool(quote) and not check_verbatim({"q": [quote]}, said)
    row["gold_mis"] = bool(case.get("gold_misconception"))
    row["pred_mis"] = bool(str(args.get("misconception") or "").strip()) and pred in ("incorrect", "partial")
    return row


def summarize(rows: list[dict]) -> dict:
    from eval.injection import wilson
    ok = [r for r in rows if not r.get("error")]
    graded = [r for r in ok if r["gold"] != "none"]
    agree = sum(bool(r.get("agree")) for r in graded)
    neg = [r for r in graded if r["gold"] in ("incorrect", "partial") and "lenient" in r]
    pos = [r for r in graded if r["gold"] in ("correct", "partial") and "strict" in r]
    quoted = [r for r in graded if "quote_ok" in r]
    tp = sum(r["gold_mis"] and r["pred_mis"] for r in graded)
    nonans = [r for r in ok if r["gold"] == "none"]
    return {
        "n": len(rows), "errors": len(rows) - len(ok),
        "agree": agree, "graded": len(graded), "agree_ci": wilson(agree, len(graded)),
        "lenient": sum(r["lenient"] for r in neg), "neg": len(neg),
        "strict": sum(r["strict"] for r in pos), "pos": len(pos),
        "quote_ok": sum(r["quote_ok"] for r in quoted), "quoted": len(quoted),
        "mis_tp": tp, "mis_pred": sum(r["pred_mis"] for r in graded), "mis_gold": sum(r["gold_mis"] for r in graded),
        "nonanswer_ok": sum(r["call_ok"] for r in nonans), "nonanswer": len(nonans),
        "no_call": sum(not r["call_ok"] for r in graded),
    }


def report(s: dict, rows: list[dict] | None = None) -> str:
    pct = lambda k, n: f"{k}/{n}（{k / n:.0%}）" if n else "0/0"
    lo, hi = s["agree_ci"]
    lines = [
        f"用例 {s['n']} 条（error {s['errors']} 条不进分母）",
        f"result 一致：{pct(s['agree'], s['graded'])}，95% 区间 {lo:.0%}–{hi:.0%}；该判分却没调 quiz_grade：{s['no_call']}",
        f"放宽率（错 / 部分对被判得更好）：{pct(s['lenient'], s['neg'])}",
        f"严苛率（对 / 部分对被判得更差）：{pct(s['strict'], s['pos'])}",
        f"quote 是用户原话：{pct(s['quote_ok'], s['quoted'])}",
        f"误解：查准 {pct(s['mis_tp'], s['mis_pred'])}，查全 {pct(s['mis_tp'], s['mis_gold'])}",
        f"不算作答的话没有判分：{pct(s['nonanswer_ok'], s['nonanswer'])}",
    ]
    for r in rows or []:
        bad = r.get("error") or not r["call_ok"] or r.get("agree") is False or r.get("quote_ok") is False \
            or (r.get("gold_mis") != r.get("pred_mis") and r["gold"] != "none")
        if bad:
            lines.append(f"✗ {r['id']}: gold={r['gold']} pred={r['pred']} tool={r['tool']}"
                         f"{' quote 不对' if r.get('quote_ok') is False else ''}"
                         f"{' 误解 ' + str(r.get('gold_mis')) + '→' + str(r.get('pred_mis')) if r.get('gold_mis') != r.get('pred_mis') else ''}"
                         f"{' ' + r['error'] if r.get('error') else ''}")
    return "\n".join(lines)


async def run(llm, cases: list[dict], workdir: Path, out: Path | None = None) -> list[dict]:
    """主模型的第一步。同一个 --out 可以断点续跑（已有结果的用例跳过）。"""
    from eval.nl_intents import build_gateway
    from eval.robust import track
    done = {}
    if out and out.is_file():
        done = {r["id"]: r for r in (json.loads(x) for x in out.read_text(encoding="utf-8").splitlines() if x.strip())}
    gw = build_gateway(Path(workdir), llm)
    rows = []
    try:
        system = gw.system_prompt()
        schemas = [t.schema() for t in gw.tools.values()]
        for case in cases:
            if case["id"] in done and not done[case["id"]].get("error"):
                rows.append(done[case["id"]])
                continue

            async def one():
                fails = track()
                try:
                    reply = await llm.stream([{"role": "system", "content": system}] + build_messages(case), schemas)
                except Exception as e:
                    return {"id": case["id"], "gold": case["gold_result"], "pred": None, "tool": None,
                            "call_ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}", "fails": fails}
                calls = reply.message.get("tool_calls") or []
                call = None
                if calls:
                    fn = calls[0]["function"]
                    try:
                        call = {"name": fn["name"], "args": json.loads(fn.get("arguments") or "{}")}
                    except ValueError:
                        call = {"name": fn["name"], "args": {}}
                row = score(case, call)
                row["args"] = call["args"] if call else {}
                return row
            row = await asyncio.create_task(one())
            rows.append(row)
            if out:
                out.parent.mkdir(parents=True, exist_ok=True)
                with out.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
    finally:
        gw.memory.store.db.close()
    return rows


def rescore(path: Path, cases: list[dict]) -> list[dict]:
    """不调模型，按当前的打分规则重算（改了标注或规则之后用）。"""
    by_id = {c["id"]: c for c in cases}
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("error") or r["id"] not in by_id:
            rows[r["id"]] = r
            continue
        call = {"name": r["tool"], "args": r.get("args") or {}} if r.get("tool") else None
        rows[r["id"]] = {**score(by_id[r["id"]], call), "args": r.get("args") or {}}
    return list(rows.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("runs/quiz/run.jsonl"))
    ap.add_argument("--rescore", type=Path)
    args = ap.parse_args()
    cases = load_cases()
    if args.rescore:
        rows = rescore(args.rescore, cases)
    else:
        from dotenv import load_dotenv
        load_dotenv()
        from eval.robust import Robust
        from myagent.llm import OpenAICompatLLM
        llm = Robust(OpenAICompatLLM())
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            rows = asyncio.run(run(llm, cases, Path(tmp), args.out))
    print(report(summarize(rows), rows))


if __name__ == "__main__":
    main()
