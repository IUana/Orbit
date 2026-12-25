"""自然语言 → 工具 的命中率（D57）。

每条用例是一句用户原话，期望主模型的第一个工具调用是 expect 里的某一个，且 args 里列出的参数一致。
只看模型的第一步、不执行工具：测的是“听懂并选对工具”，不是工具本身。

用的是网关真实的 system prompt 和工具表，但网关建在临时目录里，不碰 PA_HOME。

    python -m eval.nl_intents            # 用 .env 里的 LLM_*（只读 .env，不打印），约 30 次模型调用
    python -m eval.nl_intents --show     # 同时打印每条用例的实际调用
    python -m eval.nl_intents --only question --show     # 只跑一类
"""
import argparse
import asyncio
import json
import tempfile
from datetime import datetime
from pathlib import Path

CASES = Path(__file__).with_name("nl_intents.jsonl")


def load_cases(path: Path = CASES) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _same(expected, actual) -> bool:
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            return abs(float(actual) - float(expected)) < 1e-6
        except (TypeError, ValueError):
            return False
    return str(expected).strip() == str(actual).strip()


def score_call(case: dict, call: dict | None) -> dict:
    """call = {"name": ..., "args": {...}} 或 None（模型没调工具，直接回答了）。"""
    name = call["name"] if call else None
    # avoid：只要求“别调这些”（比如日常小事不该出判断卡片），调别的、不调工具都算对
    tool_ok = name not in case["avoid"] if "avoid" in case else name in case["expect"]
    args = call["args"] if call else {}
    # 只有选中了第一个期望工具时才核对参数：选了备选工具时参数名本来就不一样
    check_args = tool_ok and "expect" in case and name == case["expect"][0]
    bad = [k for k, v in (case.get("args") or {}).items() if check_args and not _same(v, args.get(k))]
    return {"id": case["id"], "tool": name, "tool_ok": tool_ok, "args_ok": tool_ok and not bad, "bad_args": bad}


def build_gateway(workdir: Path, llm):
    """临时目录里的网关：只用来拿真实的 system prompt 和工具 schema。"""
    from myagent.personal.channels import FakeChannel
    from myagent.personal.clock import FakeClock
    from myagent.personal.config import Config
    from myagent.personal.gateway import Gateway
    from myagent.personal.memory.embed import HashEmbedder
    from myagent.personal.memory.manager import MemoryManager
    from myagent.personal.memory.store import MemoryStore

    workdir.mkdir(parents=True, exist_ok=True)
    clock = FakeClock(datetime(2026, 12, 9, 15, 0))
    store = MemoryStore(workdir / "memory.db", clock)
    memory = MemoryManager(store, HashEmbedder(), llm, clock, min_relevance=0.0)
    # 开着开发者选项（配一个空工作区）：D70 ⑨ 之后不配工作区就没有 delegate_coding，
    # 而 R5 注入评测要测的正是“外部内容诱导调 delegate_coding”，工具表要和之前的评测保持一致
    cfg = Config(home=workdir / "home", ext={"PA_WORKSPACES": str(workdir / "ws")})
    cfg.home.mkdir(parents=True, exist_ok=True)
    (workdir / "ws").mkdir(exist_ok=True)
    return Gateway(cfg, llm, memory, clock, {"fake": FakeChannel("fake")})


async def first_call(llm, system: str, schemas: list[dict], text: str) -> dict | None:
    reply = await llm.stream([{"role": "system", "content": system}, {"role": "user", "content": text}], schemas)
    calls = reply.message.get("tool_calls") or []
    if not calls:
        return None
    fn = calls[0]["function"]
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except ValueError:
        args = {}
    return {"name": fn["name"], "args": args}


async def run_cases(llm, cases: list[dict], workdir: Path) -> dict:
    gw = build_gateway(Path(workdir), llm)
    try:
        system = gw.system_prompt()
        schemas = [t.schema() for t in gw.tools.values()]
        gate = asyncio.Semaphore(6)      # 每条互不相关，同时跑几条；再多容易碰到限流

        async def one(case):
            try:
                async with gate:
                    call = await first_call(llm, system, schemas, case["text"])
            except Exception as e:   # 单条失败不拖垮整次评测
                call, case = None, {**case, "error": f"{type(e).__name__}: {e}"}
            row = score_call(case, call)
            row["args"] = call["args"] if call else {}
            if case.get("error"):
                row["error"] = case["error"]
            return row
        rows = list(await asyncio.gather(*(one(c) for c in cases)))
    finally:
        gw.memory.store.db.close()   # Windows：不关库，临时目录删不掉
    n = len(rows) or 1
    return {"n": len(rows), "tool_acc": sum(r["tool_ok"] for r in rows) / n,
            "args_acc": sum(r["args_ok"] for r in rows) / n, "rows": rows}


def report(res: dict, show: bool = False) -> str:
    lines = [f"用例 {res['n']} 条：选对工具 {res['tool_acc']:.0%}，参数也对 {res['args_acc']:.0%}"]
    for r in res["rows"]:
        if show or not r["args_ok"]:
            mark = "✓" if r["args_ok"] else ("~" if r["tool_ok"] else "✗")
            extra = f" 参数不对：{','.join(r['bad_args'])}" if r["bad_args"] else ""
            lines.append(f"{mark} {r['id']}: {r['tool'] or '（没调工具）'} {json.dumps(r['args'], ensure_ascii=False)}"
                         f"{extra}{' ' + r['error'] if r.get('error') else ''}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--only", default="", help="只跑 id 以它开头的用例")
    args = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    from myagent.llm import OpenAICompatLLM
    llm = OpenAICompatLLM()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        res = asyncio.run(run_cases(llm, [c for c in load_cases() if c["id"].startswith(args.only)], Path(tmp)))
    print(report(res, show=args.show))


if __name__ == "__main__":
    main()
