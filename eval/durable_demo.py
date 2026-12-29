"""D97 演示：真的网关、真的模型，做到一半杀掉网关，看它自己接不接得上。

    python -m eval.durable_demo                # 假模型走一遍，不花钱，先看脚本通不通
    python -m eval.durable_demo --live         # 真模型：对话、编码各断一次，约 10 次调用，每次约 1 万输入 token
    python -m eval.durable_demo --only table   # 给一张表，让它算一算、画张图（D98 第 4 步的“跑一段代码”），不杀网关；加 --live 约 2–4 次调用

数据目录、工作区都是临时的；只把主模型的配置传给网关，后台整理和向量走本机的假服务，飞书、邮箱、日历一概不带。
超过 MAX_CALLS 次调用或 MAX_SECONDS 秒就停。审批只放行派编码任务，和在工作区里跑测试、看文件的命令。
"""
import argparse
import asyncio
import http.server
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_CALLS, MAX_SECONDS = int(os.environ.get("DEMO_MAX_CALLS", 20)), 180
SAFE = re.compile(r"^(python|py|pytest|dir|ls|type|cat|cd|Get-ChildItem|Get-Content)\b[^;|&<>`$]*$", re.I)
CHAT = "今天午饭 35 元，奶茶 18 元，分两笔记上，再告诉我这个月一共花了多少"
CHECK = """python -c "import test_stats as t; done = [f() for n, f in vars(t).items() if n.startswith('test_')]; print(len(done), 'passed')\""""      # 沙箱里没装 pytest，不为演示去下载
TABLE = "看看 {path} 这张表，算一下每个人三科的总分和平均分，谁的英语进步空间最大，再画一张总分的柱状图"
SCORES = "姓名,数学,英语,物理\n小林,91,78,88\n小周,84,93,79\n小吴,67,59,95\n小郑,96,85,90\n"
SUMS = ("257", "256", "221", "271")
DRAW = """import csv, struct, zlib
rows = [(r["姓名"], sum(int(r[k]) for k in ("数学", "英语", "物理"))) for r in csv.DictReader(open("成绩.csv", encoding="utf-8"))]
for name, n in rows: print(name, n, round(n / 3, 1))
w, h = 480, 300        # 演示脚本不为了画图去装库：自己拼一张最简单的图
line = lambda y: b"\\0" + b"".join(b"\\x3a\\x6e\\xa5" if 20 < x % 120 < 100 and h - y < rows[x // 120][1] else b"\\xff" * 3 for x in range(w))
part = lambda k, d: struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))
open("总分.png", "wb").write(b"\\x89PNG\\r\\n\\x1a\\n" + part(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + part(b"IDAT", zlib.compress(b"".join(map(line, range(h))))) + part(b"IEND", b""))
"""
CODE = "工作区 {ws} 里的 stats.py，median 遇到偶数个数时算错了。修好它，再跑一遍 test_stats.py 确认"
STATS = '''def mean(xs):
    return sum(xs) / len(xs)


def median(xs):
    """中位数。"""
    s = sorted(xs)
    return s[len(s) // 2]
'''
TEST = '''from stats import mean, median


def test_mean():
    assert mean([1, 2, 3]) == 2


def test_median_odd():
    assert median([3, 1, 2]) == 2


def test_median_even():
    assert median([4, 1, 3, 2]) == 2.5
'''
began = time.time()


def say(*a):
    print(f"[{time.time() - began:5.1f}s]", *a, flush=True)


# ---------------- 本机的假服务 ----------------
def scripted(messages) -> dict | str:
    """--live 之外用的主模型：只看对话做到哪了。"""
    call = lambda i, name, **a: {"id": i, "type": "function", "index": 0, "function": {"name": name, "arguments": json.dumps(a, ensure_ascii=False)}}
    done = [c["function"]["name"] for m in messages for c in m.get("tool_calls") or []]
    if "coding agent" in str(messages[0]["content"]):
        steps = (call("r", "read_file", path="stats.py"),
                 call("e", "edit_file", path="stats.py", old_text="return s[len(s) // 2]", new_text="n = len(s) // 2\n    return s[n] if len(s) % 2 else (s[n - 1] + s[n]) / 2"),
                 call("s", "shell", command=CHECK))
        return next(({"tool_calls": [s]} for s in steps if s["function"]["name"] not in done), "修好了，测试全过")
    asked = str([m["content"] for m in messages if m["role"] == "user"][-1])
    if found := re.search(r"看看 (\S+成绩\.csv)", asked):
        if messages[-1]["role"] != "tool":
            return {"tool_calls": [call("t", "run_code", code=DRAW, files=[found[1]])]}
        return "算好了：\n" + str(messages[-1]["content"]).split("\n做出来的文件")[0]
    if "stats.py" in asked:
        return "派出去了" if messages[-1]["role"] == "tool" else {"tool_calls": [call("d", "delegate_coding", task="修好 median", workspace=re.search(r"工作区 (\S+)", asked)[1])]}
    n = done.count("ledger_add")
    return "记好了，一共 53 元" if n == 2 else {"tool_calls": [call(f"l{n}", "ledger_add", amount=(35, 18)[n], note=("午饭", "奶茶")[n])]}


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        if self.path.endswith("embeddings"):
            n = len(body["input"]) if isinstance(body["input"], list) else 1
            return self.out({"object": "list", "model": "e", "usage": usage, "data": [{"object": "embedding", "index": i, "embedding": [0.1] * 16} for i in range(n)]})
        if not body.get("stream"):
            return self.out({"id": "x", "object": "chat.completion", "created": 1, "model": "m", "usage": usage,
                             "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}]})
        time.sleep(1.5)                      # 像真模型那样想一会儿，杀的时候才正好在等它
        reply = scripted(body["messages"])
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        chunk = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
        for part in ({"choices": [{"index": 0, "delta": reply if isinstance(reply, dict) else {"content": reply}, "finish_reason": None}]},
                     {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if isinstance(reply, dict) else "stop"}]}, {"choices": [], "usage": usage}):
            self.wfile.write(("data: " + json.dumps(chunk | part) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def out(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *a):              # 网关被杀，连接断了：本来就是要的
        pass


def environment(home: Path, vault: Path, ws: Path, live: bool) -> dict:
    """只带主模型的配置：别的密钥、真的数据目录一概不进来。"""
    server = Server(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ours = ("LLM_", "BG_LLM", "QUARANTINE", "REVIEW", "EMB_", "FEISHU", "PA_", "MAIL", "CAL_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(ours)}
    env |= {"PA_HOME": str(home), "PA_VAULT": str(vault), "PA_WORKSPACES": str(ws), "PA_DEV_ENV": "0", "PA_MODULES": "learning,life,ledger,coding",
            "PA_MORNING_BRIEF": "off", "PA_EVENING_CHECKIN": "off", "PA_SUGGESTIONS": "off", "PYTHONIOENCODING": "utf-8",
            "NO_PROXY": ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1"]))}
    for p in ("LLM", "BG_LLM", "QUARANTINE_LLM", "EMB"):
        env |= {f"{p}_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1", f"{p}_MODEL_ID": "fake", f"{p}_API_KEY": "fake"}
    if live:
        from dotenv import dotenv_values
        env |= {k: v for k, v in {**dotenv_values(ROOT / ".env"), **os.environ}.items() if v and k.startswith("LLM_")}
    return env


# ---------------- 用户这一边 ----------------
class User:
    def __init__(self, home: Path, env: dict):
        self.home, self.env, self.conn, self.commands = home, env, None, []

    def orbit(self, *args) -> str:
        r = subprocess.run([sys.executable, "-m", "myagent.pa", *args], cwd=ROOT, env=self.env, capture_output=True, encoding="utf-8", timeout=60)
        return (r.stdout + r.stderr).strip()

    def pid(self) -> int:
        return json.loads((self.home / "gateway.json").read_text(encoding="utf-8"))["pid"]

    def rows(self, sql: str) -> list:
        db = sqlite3.connect(f"file:{(self.home / 'memory.db').as_posix()}?mode=ro", uri=True)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def spent(self) -> tuple:
        return self.rows("SELECT COUNT(*), COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0) FROM llm_usage WHERE caller = 'main'")[0]

    async def connect(self, not_pid: int = 0):
        from myagent.pa.client import connect
        for _ in range(100):
            try:
                if self.pid() != not_pid:
                    self.conn = await connect(self.home, client="tui")
                    return await self.conn.send({"type": "ready"})
            except Exception:
                pass
            await asyncio.sleep(0.2)
        raise SystemExit("网关没起来")

    async def kill(self):
        """杀掉网关，等它自己起来。"""
        pid = self.pid()
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        say("★ 正在等模型回答，杀掉网关")
        t = time.time()
        await self.connect(pid)
        say(f"  网关自己起来了，用了 {time.time() - t:.1f} 秒")

    async def watch(self, *, kill_after: str = "", until: str = "") -> str | None:
        """看着它跑，该批的批。kill_after：这个工具做完、正在等模型的时候杀掉网关。返回最后的回复；写了 until 的，等到标题里有它的那张卡片。"""
        started = time.time()
        while True:
            if time.time() - started > MAX_SECONDS or self.spent()[0] > MAX_CALLS:
                self.orbit("stop")
                raise SystemExit(f"停下：超过 {MAX_CALLS} 次调用或 {MAX_SECONDS} 秒")
            try:
                m = await asyncio.wait_for(self.conn.recv(), 5)
            except asyncio.TimeoutError:
                continue
            if m is None:
                raise SystemExit("连接断了")
            kind = m["type"]
            if kind == "tool_end":
                say("  做完一步：", m.get("name"))
                if m.get("name") == kill_after:
                    await asyncio.sleep(1)
                    return await self.kill()
            elif kind == "approval_request":
                ok = m["tool"] == "delegate_coding"
                if m["tool"] == "shell":
                    command = (re.search(r'"command": "((?:[^"\\]|\\.)*)"', m["summary"]) or [None, m["summary"].split("\n")[-1]])[1].strip()
                    self.commands.append(command)
                    ok = bool(SAFE.match(command))
                say("  要批准：", m["tool"], self.commands[-1] if m["tool"] == "shell" else "", "→", "允许" if ok else "拒绝")
                await self.conn.send({"type": "approval", "id": m["id"], "choice": "once" if ok else "deny"})
            elif kind in ("proactive", "card"):
                say("  Orbit：", m.get("title") or "", str(m.get("text"))[:160].replace("\n", " "))
                if until and until in str(m.get("title")):
                    return m["text"]
            elif kind == "reply" and not m.get("running") and not until:
                say("  回复：", str(m["text"])[:400].replace("\n", " "))
                return m["text"]

    async def edited(self):
        """后台的编码不往对话里报每一步，看它的日志：改完文件、正在等模型的时候。"""
        t = time.time()
        while time.time() - t < MAX_SECONDS:
            for p in (self.home / "subagents").glob("*.jsonl"):
                if '"edit_file"' in (text := p.read_text(encoding="utf-8", errors="replace")) and '"role": "tool"' in text.split('"edit_file"')[-1]:
                    return await asyncio.sleep(1)
            await asyncio.sleep(0.1)
        raise SystemExit("等了很久也没改文件")

    async def task(self, title: str, text: str, kill_after: str = ""):
        before, t = self.spent(), time.time()
        say(f"== {title}：{text}")
        await self.conn.send({"type": "input", "text": text, "id": title, "if_busy": "queue"})
        if kill_after:
            await self.watch(kill_after=kill_after)
            reply = await self.watch()
        else:
            reply = await self.watch()          # 编码：派出去就回话，在后台做
            await self.edited()
            await self.kill()
            await self.watch(until="编码结果")
        calls, given, got = (b - a for a, b in zip(before, self.spent()))
        say(f"  这件事：{calls} 次调用，输入 {given}、输出 {got} token，{time.time() - t:.0f} 秒（被杀那一刻正在等的那次请求没有记到，另算）")
        return reply


async def table(user: User, path: Path):
    """给一张表：代码在断网的沙箱里跑，没有审批，图跟在回复后面。"""
    before, t = user.spent(), time.time()
    say(f"== 算一张表：{TABLE.format(path=path)}")
    await user.conn.send({"type": "input", "text": TABLE.format(path=path), "id": "table", "if_busy": "queue"})
    reply = await user.watch()
    await user.watch(until="做好的文件")
    calls, given, got = (b - a for a, b in zip(before, user.spent()))
    made = [p for p in (user.home / "ext_data" / "coding" / "made").rglob("*") if p.is_file()]
    say(f"  这件事：{calls} 次调用，输入 {given}、输出 {got} token，{time.time() - t:.0f} 秒")
    say(f"  核对：总分说对了 {sum(n in reply for n in SUMS)} / {len(SUMS)} 个；做出来 {'、'.join(f'{p.name}（{p.stat().st_size / 1024:.0f} KB）' for p in made)}")
    keep = ROOT / "runs" / "demo" / "table"
    keep.mkdir(parents=True, exist_ok=True)
    for p in made:
        shutil.copyfile(p, keep / p.name)
    say(f"  图留了一份在 {keep}")


def dangling(path: Path) -> int:
    from myagent.session import Session
    messages = Session(path).messages()
    return len({c["id"] for m in messages for c in m.get("tool_calls") or []} ^ {m["tool_call_id"] for m in messages if m["role"] == "tool"})


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="用真的模型，花钱")
    ap.add_argument("--only", choices=["chat", "code", "table"])
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    tmp = Path(tempfile.mkdtemp(prefix="orbit-demo-"))
    home, vault, ws = (tmp / n for n in ("home", "kb", "ws"))
    for d in (home, vault, ws):
        d.mkdir()
    (ws / "stats.py").write_text(STATS, encoding="utf-8")
    (ws / "test_stats.py").write_text(TEST, encoding="utf-8")
    user = User(home, environment(home, vault, ws, args.live))
    try:
        say(user.orbit("start"))
        await user.connect()
        if args.only == "table":
            (tmp / "成绩.csv").write_text(SCORES, encoding="utf-8")
            await table(user, tmp / "成绩.csv")
        if args.only in (None, "chat"):
            await user.task("对话", CHAT, "ledger_add")
            say("  核对：账本里", user.rows("SELECT note, amount FROM ledger ORDER BY id"))
        if args.only in (None, "code"):
            before = (ws / "stats.py").read_bytes()
            await user.task("编码", CODE.format(ws=ws.as_posix()))
            say("  核对：没点合之前，原项目", "没有动" if (ws / "stats.py").read_bytes() == before else "被改了（不对）")
            for text in ("/编码 1", "/编码 1 合"):
                await user.conn.send({"type": "input", "text": text, "id": text, "if_busy": "queue"})
                await user.watch()
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_stats.py"], cwd=ws, capture_output=True, encoding="utf-8", errors="replace")
            logs = list((home / "subagents").glob("*.jsonl"))
            edits = sum(c["function"]["name"] in ("edit_file", "write_file") for p in logs for line in p.read_text(encoding="utf-8").splitlines()
                        for c in (json.loads(line).get("message") or {}).get("tool_calls") or [])
            say(f"  核对：我自己再跑一遍测试：{r.stdout.strip().splitlines()[-1]}；编码日志 {len(logs)} 份，改文件 {edits} 次")
        say("  核对：没有结果的工具调用", sum(dangling(p) for p in [*home.glob("sessions/*.jsonl"), *home.glob("subagents/*.jsonl")]), "个；一共",
            "%d 次调用，输入 %d、输出 %d token" % user.spent())
        await user.conn.close()
    finally:
        user.orbit("stop")
        for _ in range(20):                  # 刚停下的进程还占着文件，等它放开
            shutil.rmtree(tmp, ignore_errors=True)
            if not tmp.exists():
                break
            time.sleep(0.5)


if __name__ == "__main__":
    asyncio.run(main())
