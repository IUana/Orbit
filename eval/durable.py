"""D97：程序被强行结束，任务接不接得上。真的起进程、真的杀，新旧代码各跑一遍；假模型，不联网、不花钱。

    python -m eval.durable                     # 新代码对旧代码（D97 之前的 8c918af，从 git 里取），约 1 分钟，结果写进 eval/durable_report.md
    python -m eval.durable --old ""            # 只跑新代码

三种任务：对话（查记忆 → 记账 → 回答）、编码（读 → 写文件 → 跑命令 → 汇报）、排行程（查车次 → 规划 → 改一次 → 出预览）。
每次写会话日志、提交数据库、动工作区里的文件都是一个存盘点，前后各杀一次；再起一个进程，看它自己接不接得上。
假模型只看对话做到哪了：上文里做过的步骤不会再要一遍，断在哪都接得上，所以没接上就是程序的问题。
做没做完看实际结果（账本里有没有那笔、文件写了没有），不看它自己怎么说。
"""
import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OLD = "8c918af"
TASKS = {"对话": "午饭 35，记一下", "编码": "不用沙箱，给计数器加一", "排行程": "12-20 去上海开会，帮我排一下"}
LIVE = "## 真模型演示"
DONE = {"对话": "记好了", "编码": "改好了", "排行程": "排好了"}


# ---------------- 子进程：在某一版代码上跑一段 ----------------
class Points:
    """数存盘点。到第 kill 个的前面（或后面）直接结束进程，什么收尾都不跑。"""

    def __init__(self):
        self.n, self.kill, self.side, self.on = 0, 0, "", False

    def __call__(self, fn, *a, **kw):
        if not self.on:
            return fn(*a, **kw)
        self.n += 1
        if (self.n, self.side) == (self.kill, "before"):
            os._exit(9)
        out = fn(*a, **kw)
        if (self.n, self.side) == (self.kill, "after"):
            os._exit(9)
        return out


def watch(points):
    """会话日志、数据库提交。新旧代码的数据库连接不一样，都从 sqlite3.connect 这里接管。"""
    import sqlite3

    from myagent.session import Session
    append, connect = Session.append, sqlite3.connect
    Session.append = lambda self, *a, **kw: points(append, self, *a, **kw)

    def counted(*a, factory=sqlite3.Connection, **kw):
        class Db(factory):
            def __exit__(self, *e):
                return points(super().__exit__, *e) if self.in_transaction and not getattr(self, "holding", False) else super().__exit__(*e)

            def release(self, keep=True):
                return points(super().release, keep) if self.total_changes > self._start else super().release(keep)
        return connect(*a, factory=Db, **kw)
    sqlite3.connect = counted


def build(home: Path, task: str, points: Points):
    """搭一个网关：假模型、假渠道、假的车次。模型问了几次、动过哪些东西，都写在 home/said.txt 里。"""
    from helpers import OfflineSources, call, make_gateway, plan_for

    from myagent.extensions import coding
    pc = getattr(coding, "direct", None)            # D98 起默认在沙箱里；这里比的是断了接不接得上，两版都直接在临时目录里跑
    from myagent.llm import FakeLLM
    from myagent.personal.channels import FakeChannel
    from myagent.tools import make_tools
    ws = home / "ws"
    ws.mkdir(parents=True, exist_ok=True)

    def write(kind, text=""):
        with (home / "said.txt").open("a", encoding="utf-8") as f:
            f.write(json.dumps([kind, text], ensure_ascii=False) + "\n")

    def model(messages):
        write("model")
        ids, had = [c["id"] for m in messages for c in m.get("tool_calls") or []], [m["tool_call_id"] for m in messages if m["role"] == "tool"]
        if sorted(ids) != sorted(had):
            raise RuntimeError("400: tool_calls must be followed by tool messages")       # 真的模型服务就是这样拒绝的
        last = messages[-1]
        if "coding agent" in messages[0]["content"]:
            got = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}

            def did(c):         # 上文写明没执行的要做；说不清做没做的，像真的模型那样先看一眼再决定
                text = got[c["id"]]
                return not text.startswith("没有执行") and (not text.startswith("程序在执行这一步时被强行结束") or c["function"]["name"] != "write_file" or (ws / "n.txt").exists())
            done = [c["function"]["name"] for m in messages for c in m.get("tool_calls") or [] if did(c)]
            steps = (call("a", "read_file", path="n.txt"), call("b", "write_file", path="n.txt", content="1"), call("c", "shell", command="echo ok"))
            return next(({"tool_calls": [s]} for s in steps if s["function"]["name"] not in done), "n.txt 改成了 1")
        n = sum(1 for m in messages if m["role"] == "tool")
        if task == "对话":
            return "记好了，35 元" if "已记账" in str(last["content"]) else {"tool_calls": [
                call(f"m{n}", "ledger_add", amount=35, note="午饭") if last["role"] == "tool" else call(f"m{n}", "memory_search", query="午饭")]}
        if last["role"] == "tool":
            return DONE[task]
        return {"tool_calls": [call(f"m{n}", "delegate_coding", task="给计数器加一", workspace=str(ws), **({"where": "pc"} if pc else {})) if task == "编码" else
                               call(f"m{n}", "travel_plan", request="12-20 从北京去上海 3 天 参加会议")]}

    def travel(messages):
        write("model")
        done = sum(m["role"] == "assistant" for m in messages)
        return ({"tool_calls": [call("t", "train_search", from_city="北京", to_city="上海", date="2026-12-20")]} if not done else
                "这不是 JSON" if done == 1 else plan_for(messages))

    class User(FakeChannel):
        async def ask_approval(self, req):
            return "once"

        async def reply(self, text):
            await super().reply(text)
            write("reply", text)

        async def send(self, text):
            await super().send(text)
            write("reply", text)

    class Lookups(OfflineSources):
        async def train_search(self, *a, **kw):
            write("lookup")
            return await super().train_search(*a, **kw)

    def tools(root, *hide):
        out = make_tools(root, *hide)
        for name in ("write_file", "shell"):
            def run(_name=name, _run=out[name].run, **args):
                def act():
                    write("act", _name)
                    return _run(**args)
                return points(act)
            out[name].run = run
        return out
    (pc or coding).make_tools = tools
    train = {"code": "G1", "from": "北京南", "to": "上海虹桥", "depart": "06:30", "arrive": "11:24", "duration": "04:54",
             "seats": {"二等座": "有"}, "price": {"二等座": 795.0}}
    extra = {"ext": {"PA_WORKSPACES": str(ws)}} if task == "编码" else {}
    gw, *_ = make_gateway(home, model, channels={"fake": User()}, morning_brief="off", evening_checkin="off",
                          travel_llm=FakeLLM(script=travel), travel_sources=Lookups(trains={("北京", "上海", "2026-12-20"): [train]}), **extra)
    gw.scheduler.run_forever = lambda *a, **kw: asyncio.sleep(3600)
    if hasattr(gw, "recovery"):
        gw.recovery.wait = 0.0
    return gw


async def idle(gw):
    """等到没有事可做。"""
    quiet = 0
    while quiet < 5:
        await asyncio.sleep(0.01)
        quiet = 0 if gw.busy() or not gw.inbox.empty() or getattr(getattr(gw, "recovery", None), "todo", None) else quiet + 1


async def first(gw, task, points):
    """说一句，跑到底（或者跑到被杀）。"""
    from myagent.personal.channels import Inbound
    server = asyncio.create_task(gw.run_forever())
    await asyncio.sleep(0)
    gw.main_agent()
    points.on = True
    getattr(gw, "submit", gw.inbox.put_nowait)(Inbound("fake", TASKS[task]))
    await asyncio.sleep(0.02)
    if gw.main_task:
        await gw.main_task
    points.on = False
    gw.shutdown()
    await server


async def second(gw):
    """重启：什么都不说，看它自己接不接得上；它要是问了，就点一下。返回点了几下。"""
    server = asyncio.create_task(gw.run_forever())
    await idle(gw)
    clicks = 0
    for _ in range(3):
        value = next((b["value"] for c in gw.channels["fake"].cards for e in c.get("elements", []) for b in e.get("actions", [])
                      if b["value"].get("kind") == "resume" and b["value"]["action"] == "yes"), None)
        waiting = gw.approvals.waiting() if hasattr(gw.approvals, "waiting") else []
        if not waiting and not (value and gw.unfinished.left()):
            break
        clicks += 1
        gw.on_card_action({"kind": "approval", "approval_id": waiting[0]["card"] if "card" in waiting[0].keys() else f"p{waiting[0]['id']}", "choice": "once"}
                          if waiting else value, "fake")
        await idle(gw)
    gw.shutdown()
    await server
    return clicks


def outcome(home: Path, task: str, gw, clicks: int, before: list) -> dict:
    said = [json.loads(x) for x in (home / "said.txt").read_text(encoding="utf-8").splitlines()]
    count = Counter(k for k, _ in said)
    db = gw.memory.store.db
    kept = any("raw" in e for e in gw.main_agent().session.events) or bool(count["reply"])
    if task == "对话":
        did = db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
    elif task == "编码":
        did = max(Counter(t for k, t in said if k == "act").values(), default=0) if (home / "ws" / "n.txt").exists() else 0
    else:
        did = db.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'trip_preview:%' AND value LIKE '%pending%'").fetchone()[0]
    messages = gw.main_agent().session.messages()
    ids = {c["id"] for m in messages for c in m.get("tool_calls") or []}
    # 说做完了、其实什么都没做的不算：假模型只管照着说，不核对的话会把“工具被拒绝了”也算成做完
    return {"told": did > 0 and any(k == "reply" and DONE[task] in t for k, t in said), "early": did > 0 and any(k == "reply" and DONE[task] in t for k, t in before),
            "kept": kept, "did": did, "clicks": clicks, "model": count["model"], "lookup": count["lookup"],
            "stuck": bool(ids - {m["tool_call_id"] for m in messages if m["role"] == "tool"})}


def only(code: str):
    """核对加载的模块全在这一版目录里：项目装成开发模式时，旧代码里没有的模块会悄悄找到新代码那边去。"""
    mixed = [n for n, m in list(sys.modules.items()) if n.split(".")[0] in ("myagent", "helpers") and getattr(m, "__file__", None)
             and not Path(m.__file__).resolve().is_relative_to(Path(code).resolve())]
    if mixed:
        raise SystemExit(f"混进了别处的代码：{mixed}")


def child(code: str, mode: str, task: str, *rest):
    sys.path[:0] = [str(Path(code) / "tests"), code]
    points = Points()
    if mode == "make":                         # 建库要等很多次落盘，建一次、每次拷一份
        gw = build(Path(rest[0]), task, points)
        gw.main_agent()
        gw.memory.store.db.close()
        return
    if mode == "kill":
        home, points.kill, points.side = Path(rest[0]), int(rest[1]), rest[2]
        watch(points)
        asyncio.run(first(build(home, task, points), task, points))
        only(code)
        print(points.n)
        return
    for home in map(Path, rest):               # 重启不用被杀，一个进程里挨个看就行
        said = home / "said.txt"
        before = [json.loads(x) for x in said.read_text(encoding="utf-8").splitlines()] if said.exists() else []
        said.touch()
        gw = build(home, task, points)
        clicks = asyncio.run(second(gw))
        print("RESULT", json.dumps({"home": home.name, **outcome(home, task, gw, clicks, before)}, ensure_ascii=False))
        gw.memory.store.db.close()
    only(code)


# ---------------- 主进程 ----------------
def run(code, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LLM_", "BG_LLM", "QUARANTINE", "REVIEW", "EMB_", "FEISHU", "PA_", "MAIL", "CAL"))}
    return subprocess.run([sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "--child", str(code), *map(str, args)], cwd=code,
                          env={**env, "PA_DEV_ENV": "0", "PYTHONIOENCODING": "utf-8"}, capture_output=True, encoding="utf-8", timeout=300)


def table(rows: dict) -> str:
    out = ["| 任务 | 代码 | 杀了几次 | 杀之前就答完了 | 自己接着做完 | 点一下后做完 | 话还没收下 | 没做完 | 其中：事情做了、没告诉用户 | 其中：对话坏了，之后每句都报错 | 做重了 | 平均多问模型几次 |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for (task, label), (whole, results) in rows.items():
        told = [r for r in results if r["told"]]
        early = sum(r["early"] for r in told)
        lost = [r for r in results if not r["told"] and (r["kept"] or label == "旧")]
        more = sum(r["model"] for r in told) / len(told) - whole["model"] if told else 0
        out.append(f"| {task} | {label} | {len(results)} | {early} | {sum(not r['clicks'] for r in told) - early} | {sum(bool(r['clicks']) for r in told)} | {len(results) - len(told) - len(lost)} | {len(lost)} | "
                   f"{sum(r['did'] > 0 for r in lost)} | {sum(r['stuck'] for r in lost)} | {sum(r['did'] > whole['did'] for r in results)} | {more:.2f} |")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", default=OLD, help="旧代码是哪次提交；空着就只跑新代码")
    ap.add_argument("--jobs", type=int, default=max(2, (os.cpu_count() or 4) * 3 // 4))
    ap.add_argument("--out", default=str(ROOT / "eval" / "durable_report.md"))
    ap.add_argument("--keep", action="store_true", help="留着临时目录，排查用")
    args = ap.parse_args()
    began, tmp = time.time(), Path(tempfile.mkdtemp(prefix="orbit-durable-"))
    codes = {"新": ROOT}
    if args.old:
        codes = {"旧": tmp / "old", **codes}
        codes["旧"].mkdir()
        tar = subprocess.run(["git", "archive", "--format=tar", args.old], cwd=ROOT, capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-f", "-", "-C", str(codes["旧"])], input=tar, check=True)
    rows = {}
    try:
        with ThreadPoolExecutor(args.jobs) as pool:
            jobs = [(t, label) for t in TASKS for label in codes]
            def homes(t, label):
                return tmp / f"{label}-{t}"
            for label, code in codes.items():
                if (r := run(code, "make", "对话", tmp / f"blank-{label}")).returncode:
                    raise SystemExit(f"{label}代码起不来：\n{r.stderr[-1500:]}")

            def cut(j, name, *at):
                shutil.copytree(tmp / f"blank-{j[1]}", homes(*j) / name)
                return run(codes[j[1]], "kill", j[0], homes(*j) / name, *at)
            whole = dict(zip(jobs, pool.map(lambda j: cut(j, "whole", 0, "none"), jobs)))
            for j, r in whole.items():
                if r.returncode or not r.stdout.strip().isdigit():
                    raise SystemExit(f"{j} 没断的时候就没跑通：\n{r.stderr[-1500:]}")
            kills = [(j, n, side) for j in jobs for n in range(1, int(whole[j].stdout) + 1) for side in ("before", "after")]
            codes_ = list(pool.map(lambda k: cut(k[0], f"{k[1]:03d}-{k[2]}", k[1], k[2]).returncode, kills))
            missed = [k for k, c in zip(kills, codes_) if c != 9]
            if missed:
                print(f"有 {len(missed)} 次没杀成（那一次没走到这个存盘点），不算：{missed[:3]}")
            batches = []
            for j in jobs:
                done = [homes(*j) / "whole"] + [homes(*j) / f"{n:03d}-{side}" for (jj, n, side), c in zip(kills, codes_) if jj == j and c == 9]
                batches += [(j, done[i:i + 12]) for i in range(0, len(done), 12)]
            for (j, _), r in zip(batches, pool.map(lambda b: run(codes[b[0][1]], "restart", b[0][0], *b[1]), batches)):
                got = [json.loads(x[7:]) for x in r.stdout.splitlines() if x.startswith("RESULT ")]
                if r.returncode:
                    raise SystemExit(f"{j} 重启那一步出错：\n{r.stderr[-2000:]}")
                rows.setdefault(j, []).extend(got)
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)
    rows = {j: (next(r for r in rs if r["home"] == "whole"), [r for r in rs if r["home"] != "whole"]) for j, rs in rows.items()}
    if empty := [j for j, (w, _) in rows.items() if not w["told"]]:
        raise SystemExit(f"没断的时候就没做成，比不出什么：{empty}")
    text = table(rows)
    print(text)
    for (t, label), (whole_, results) in rows.items():
        if label == "新" and (bad := [r for r in results if not r["told"] and r["kept"] or r["did"] > whole_["did"]]):
            print(f"新代码没接上的（{t}）：", bad[:5])
    print(f"用时 {time.time() - began:.0f} 秒" + (f"，目录留在 {tmp}" if args.keep else ""))
    if args.old:
        out = Path(args.out)
        old = out.read_text(encoding="utf-8") if out.exists() else ""
        live = "\n" + old[old.index(LIVE):] if LIVE in old else ""       # 真模型演示是手写进去的，重跑对比不要冲掉
        out.write_text(f"""# 强行结束以后接不接得上（D97）

`python -m eval.durable` 生成。真的起进程跑网关、在存盘点前后真的杀掉，再起一个进程看它自己接不接得上。模型和渠道是假的，不联网。
旧代码是 D97 之前的 {args.old}，重启后用户什么都没说；它没有存下收到的话，所以没做完的都要用户自己发现、重新说。

- 杀之前就答完了：回复已经发出去，断在后面的收尾里。
- 自己接着做完：重启后不用管，最后收到了完整的回复。
- 点一下后做完：断在写文件、跑命令，或者等审批的时候，会发卡片先问；点了就接着做。
- 话还没收下：断在那句话存进数据库之前。客户端没等到“收到了”，会退回输入框；飞书会重新投递。
- 做重了：同一笔账、同一次写文件或跑命令、同一份预览出现了两次。

{text}
{live}""", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(*sys.argv[2:])
    else:
        main()
