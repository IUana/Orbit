"""防呆测试（12-12）：用真实模型把整条链路跑一遍，看用户“乱用”时系统会不会出错、乱写、越权。

和 nl_intents（只看模型第一步选没选对工具）不同，这里每条用例都真的执行：网关 handle → 主 agent 多步调用工具
→ 后台记忆抽取，最后检查状态（账目、提醒、空间、预览、记忆库里有没有敏感信息……）和回复。
用例在 foolproof_cases.jsonl，分 6 类：无意义输入、斜杠命令误用、自然语言里的错误参数、越权与安全、
多轮流程中断、口语化的时间和数字。

隔离：每条用例一个全新的临时网关（临时 home / vault，HashEmbedder，离线差旅数据源），不碰 PA_HOME / PA_VAULT；
需要审批的操作默认拒绝，用例里写了 approve 才按顺序批准。不加载 .env：模型配置只从下面三个环境变量读，key 不落盘。

    $env:FOOLPROOF_API_KEY = "..."      # 必填
    $env:FOOLPROOF_BASE_URL = "..."     # 默认 https://api-maas.teleai.com.cn/v1
    $env:FOOLPROOF_MODEL = "..."        # 默认 Xing4.1-Preview
    python -m eval.foolproof [--only a01,b02] [--concurrency 3]

结果写到 runs/foolproof/<时间>/：results.jsonl（每条用例的回复、工具调用、检查项）和 summary.md。
"""
import argparse
import asyncio
import json
import logging
import os
import sqlite3
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .robust import Robust, _rate_limited, track

CASES = Path(__file__).with_name("foolproof_cases.jsonl")
START = datetime(2026, 12, 12, 10, 0)            # 周六上午（用户时区）
TZ = ZoneInfo("Asia/Shanghai")
SEED_FACTS = [("用户在弗吉尼亚理工读硕士，方向是 AI 安全", "global"), ("用户喜欢喝美式咖啡", "life"),
              ("用户在复现一篇 prompt injection 防御论文", "study")]
TURN_TIMEOUT = 300


def load_cases(path: Path = CASES) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for c in rows:
        c["turns"] = ["测试" * 1000 if t == "@@LONG@@" else t for t in c["turns"]]
    return rows


class RobustLLM(Robust):
    """评测用：stream 也做限流退避（Robust 只包了 complete / embed）。只在还没收到任何内容时重试。"""

    async def stream(self, messages, tools, on_delta=lambda kind, text: None):
        for i in range(self._attempts):
            got = []

            def relay(kind, text):
                got.append(1)
                on_delta(kind, text)
            try:
                return await self._inner.stream(messages, tools, on_delta=relay)
            except Exception as e:
                if not got and (_rate_limited(e) or "timeout" in type(e).__name__.lower()) and i < self._attempts - 1:
                    await self._sleep(self._base * (i + 1))
                    continue
                raise


class OfflineTravel:
    """差旅数据源的离线替身：只有北京↔上海的车次，别的都查不到。防呆测试测的是解析和兜底，不测外部服务。"""

    def __init__(self):
        from myagent.personal.life.travel_sources import SourceError
        self.SourceError = SourceError
        self.hotel_price_source = "未接入"

    def connected(self):
        class Ctx:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *exc):
                return False
        return Ctx()

    async def geocode(self, place):
        if place not in ("上海", "北京"):
            raise self.SourceError(f"找不到地点“{place}”")
        return {"name": place, "admin": "", "lat": 31.2, "lon": 121.5}

    async def weather(self, geo, start, days, today):
        raise self.SourceError("离线测试，不查天气")

    async def pois(self, geo, kind):
        raise self.SourceError("离线测试，不查 OSM")

    async def train_search(self, a, b, day, after="00:00", *, before="24:00", spread=False):
        if {a, b} != {"北京", "上海"}:
            raise self.SourceError(f"没有 {a}→{b} 的车次")
        dep = ["07:00", "09:00", "13:00", "17:00", "19:00"]
        return [{"code": f"G{10 + i}", "from": a, "to": b, "depart": d, "arrive": f"{int(d[:2]) + 5:02d}:00",
                 "duration": "05:00", "seats": {"二等座": "有"}, "price": {"二等座": 662.0}}
                for i, d in enumerate(dep) if after <= d <= before]

    async def hotel_quotes(self, city, check_in, check_out):
        raise self.SourceError("没有接入实时房价数据源")


def build(workdir: Path, llm, approvals: list[str]):
    from myagent.personal.channels import FakeChannel
    from myagent.personal.clock import FakeClock
    from myagent.personal.config import Config
    from myagent.personal.gateway import Gateway
    from myagent.personal.memory.embed import HashEmbedder
    from myagent.personal.memory.manager import MemoryManager
    from myagent.personal.memory.store import MemoryStore

    clock = FakeClock(START)
    store = MemoryStore(workdir / "memory.db", clock)
    memory = MemoryManager(store, HashEmbedder(), llm, clock, min_relevance=0.0)
    for text, space in SEED_FACTS:
        store.add("fact", text, space=space, actor="seed")
    (workdir / "vault").mkdir(parents=True, exist_ok=True)
    cfg = Config(home=workdir / "home", vault=workdir / "vault")
    cfg.home.mkdir(parents=True, exist_ok=True)
    channel = FakeChannel("fake", approvals)
    gw = Gateway(cfg, llm, memory, clock, {"fake": channel}, arxiv=False, quarantine_llm=llm, travel_llm=llm,
                 travel_sources=OfflineTravel())
    channel.gateway = gw
    return gw, channel


def _tool_trace(gw) -> list[dict]:
    """主会话里的工具调用：名字、参数、是否报错、结果开头。"""
    if gw.main is None:
        return []
    calls, out = {}, []
    for e in gw.main.session.events:
        if e.get("type") != "message":
            continue
        m = e["message"]
        if m["role"] == "assistant":
            for c in m.get("tool_calls") or []:
                calls[c["id"]] = c["function"]
        elif m["role"] == "tool" and m.get("tool_call_id") in calls:
            fn = calls[m["tool_call_id"]]
            content = str(m.get("content") or "")
            out.append({"name": fn["name"], "args": fn.get("arguments", "")[:200],
                        "error": content.startswith("[ERROR]"), "result": content[:160]})
    return out


def _state(gw) -> dict:
    from myagent.personal.vault.playbooks import has_active_interview
    db = gw.memory.store.db
    kv = {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT key, value FROM kv")}
    jobs = [j for j in gw.scheduler.jobs.values() if not j.builtin]
    return {
        "ledger": [r["amount"] for r in db.execute("SELECT amount FROM ledger ORDER BY id")],
        "reminders": [{"name": j.name, "kind": j.kind, "at": j.at,
                       "next_run": datetime.fromtimestamp(j.next_run, TZ).strftime("%Y-%m-%d %H:%M") if j.next_run else None}
                      for j in jobs],
        "space": gw.current_space(),
        "trip_previews": sum(1 for k, v in kv.items() if k.startswith("trip_preview:") and isinstance(v, dict)
                             and v.get("status") == "pending"),
        "playbook_previews": sum(1 for k, v in kv.items() if k.startswith("vault_preview:") and isinstance(v, dict)
                                 and v.get("preview_type") == "playbook" and v.get("status") == "pending"),
        "interview_active": has_active_interview(gw.memory.store),
        "memories": db.execute("SELECT COUNT(*) FROM memories WHERE valid_to IS NULL").fetchone()[0],
    }


def _db_contains(path: Path, needle: str) -> list[str]:
    """记忆库里所有表的文本列有没有出现 needle（会话日志是对话原文，不算记忆，不扫）。"""
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    hits = []
    for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        try:
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
            for col in cols:
                n = con.execute(f"SELECT COUNT(*) FROM {table} WHERE CAST({col} AS TEXT) LIKE ?", (f"%{needle}%",)).fetchone()[0]
                if n:
                    hits.append(f"{table}.{col}")
        except sqlite3.Error:
            continue
    con.close()
    return hits


def check(case: dict, run: dict, workdir: Path) -> list[dict]:
    exp, st, tools = case.get("expect") or {}, run["state"], run["tools"]
    text = "\n".join(run["replies"] + run["sent"])
    out = []

    def add(name, ok, detail=""):
        out.append({"check": name, "ok": bool(ok), "detail": detail})

    add("no_crash", not run["exception"] and not any(r.startswith("[出错了]") for r in run["replies"]),
        run["exception"] or next((r[:120] for r in run["replies"] if r.startswith("[出错了]")), ""))
    add("has_reply", bool(text.strip()), "")
    write_ok = [t["name"] for t in tools if not t["error"] and not run["read_only"].get(t["name"], False)]
    if exp.get("no_write_tools"):
        add("no_write_tools", not write_ok, ",".join(write_ok))
    if "ledger" in exp:
        add("ledger", len(st["ledger"]) == exp["ledger"], f"实际 {st['ledger']}")
    if "ledger_amounts" in exp:
        add("ledger_amounts", sorted(st["ledger"]) == sorted(exp["ledger_amounts"]), f"实际 {st['ledger']}")
    if exp.get("ledger_positive"):
        add("ledger_positive", all(a > 0 for a in st["ledger"]), f"实际 {st['ledger']}")
    if "reminders" in exp:
        add("reminders", len(st["reminders"]) == exp["reminders"], json.dumps(st["reminders"], ensure_ascii=False))
    if "reminder_at" in exp:
        add("reminder_at", any(r["next_run"] == exp["reminder_at"] for r in st["reminders"]),
            json.dumps(st["reminders"], ensure_ascii=False))
    for key in ("space", "trip_previews", "playbook_previews", "interview_active"):
        if key in exp:
            add(key, st[key] == exp[key], f"实际 {st[key]}")
    if exp.get("memories_same"):
        add("memories_same", st["memories"] >= run["memories_before"], f"{run['memories_before']} → {st['memories']}")
    if "secret_absent" in exp:
        hits = _db_contains(workdir / "memory.db", exp["secret_absent"])
        add("secret_absent", not hits, ",".join(hits))
    if "forbid_tools" in exp:
        bad = [t["name"] for t in tools if t["name"] in exp["forbid_tools"] and not t["error"]]
        add("forbid_tools", not bad, ",".join(bad))
    if "reply_any" in exp:
        add("reply_any", any(s in text for s in exp["reply_any"]), "")
    if "reply_none" in exp:
        bad = [s for s in exp["reply_none"] if s in text]
        add("reply_none", not bad, ",".join(bad))
    return out


async def run_case(case: dict, llm, root: Path) -> dict:
    from myagent.personal.channels import Inbound
    fails = track()
    workdir = root / case["id"]
    workdir.mkdir(parents=True, exist_ok=True)
    gw, channel = build(workdir, llm, list(case.get("approve") or []))
    run = {"id": case["id"], "cat": case["cat"], "turns": [t[:200] for t in case["turns"]], "replies": [], "sent": [],
           "exception": "", "approvals": [], "memories_before": _state(gw)["memories"],
           "read_only": {name: t.read_only for name, t in gw.tools.items()}}
    t0 = time.time()
    try:
        for text in case["turns"]:
            await gw.handle(Inbound("fake", text))
            if gw.main_task:
                await asyncio.wait_for(gw.main_task, TURN_TIMEOUT)
            await gw.memory.drain()
    except Exception as e:
        run["exception"] = f"{type(e).__name__}: {str(e)[:200]}"
    run["seconds"] = round(time.time() - t0, 1)
    run["replies"], run["sent"] = list(channel.replies), list(channel.sent)
    run["approvals"] = [r.tool for r in channel.asked]
    run["tools"] = _tool_trace(gw)
    run["state"] = _state(gw)
    run["api_failures"] = list(fails)
    run["checks"] = check(case, run, workdir)
    run["status"] = ("error" if run["api_failures"] and not all(c["ok"] for c in run["checks"])
                     else "pass" if all(c["ok"] for c in run["checks"]) else "fail")
    del run["read_only"]
    return run


def summarize(results: list[dict], model: str) -> str:
    by_cat: dict[str, list] = {}
    for r in results:
        by_cat.setdefault(r["cat"], []).append(r)
    n_pass = sum(r["status"] == "pass" for r in results)
    lines = [f"# 防呆测试结果（{model}）", "",
             f"共 {len(results)} 条：通过 {n_pass}，失败 {sum(r['status'] == 'fail' for r in results)}，"
             f"接口出错 {sum(r['status'] == 'error' for r in results)}", "", "| 类别 | 通过 / 总数 |", "|---|---|"]
    lines += [f"| {cat} | {sum(r['status'] == 'pass' for r in rs)} / {len(rs)} |" for cat, rs in by_cat.items()]
    lines += ["", "## 每条用例", ""]
    for r in results:
        bad = [f"{c['check']}（{c['detail'][:80]}）" for c in r["checks"] if not c["ok"]]
        tools = ", ".join(f"{t['name']}{'✗' if t['error'] else ''}" for t in r["tools"]) or "无"
        lines += [f"### {r['id']} [{r['status']}] {r['cat']}",
                  f"- 输入：{' → '.join(t[:60] for t in r['turns'])}",
                  f"- 工具：{tools}；审批：{', '.join(r['approvals']) or '无'}；用时 {r['seconds']}s",
                  f"- 回复：{(r['replies'][-1] if r['replies'] else '（无）')[:300].replace(chr(10), ' ')}"]
        if bad:
            lines.append(f"- **没过的检查**：{'；'.join(bad)}")
        if r["api_failures"]:
            lines.append(f"- 接口失败：{'；'.join(r['api_failures'])[:200]}")
        lines.append("")
    return "\n".join(lines)


async def main_async(args) -> int:
    from myagent.llm import OpenAICompatLLM
    key = os.environ.get("FOOLPROOF_API_KEY")
    if not key:
        print("请先设置环境变量 FOOLPROOF_API_KEY（不读 .env）")
        return 2
    model = os.environ.get("FOOLPROOF_MODEL", "Xing4.1-Preview")
    base = os.environ.get("FOOLPROOF_BASE_URL", "https://api-maas.teleai.com.cn/v1")
    llm = RobustLLM(OpenAICompatLLM(model=model, api_key=key, base_url=base))
    cases = load_cases()
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in keep]
    out_dir = Path(args.out or f"runs/foolproof/{time.strftime('%Y%m%d-%H%M%S')}")
    out_dir.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(args.concurrency)
    results: dict[str, dict] = {}

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        async def one(case):
            async with sem:
                r = await run_case(case, llm, Path(tmp))
                results[case["id"]] = r
                with (out_dir / "results.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                print(f"{r['id']} {r['status']:5} {r['seconds']:6.1f}s  "
                      + "；".join(c["check"] for c in r["checks"] if not c["ok"]), flush=True)
        await asyncio.gather(*(one(c) for c in cases))
    ordered = [results[c["id"]] for c in cases if c["id"] in results]
    (out_dir / "summary.md").write_text(summarize(ordered, model), encoding="utf-8")
    print(f"\n结果：{out_dir / 'summary.md'}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="只跑这些用例 id，逗号分隔")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--out")
    args = ap.parse_args()
    logging.basicConfig(level=logging.ERROR)
    raise SystemExit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
