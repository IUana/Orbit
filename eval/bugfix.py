"""修 bug 的 10 道题（D98 第 4 步）：同一个编码子 agent、同一个模型，放进沙箱做和直接在电脑上做，各能修好几道。

    python -m eval.bugfix                          # 不调模型：用参考改法走一遍，验证题目没出错、两边都走得通，再估一下要花多少 token
    python -m eval.bugfix --live --only 账单导入     # 真模型，先试一道
    python -m eval.bugfix --live                   # 真模型，10 道 × 2 边；做过的跳过，断了再跑就接着做
    python -m eval.bugfix --report                 # 只把做过的写成报告

只有编码子 agent 用真模型，派活的主对话是写死的，不花钱。做完由代码替用户点“合进来”，再拿藏起来的测试判分：两边都在沙箱里判，判的是原项目里最后的样子。
直接在电脑上跑的那边，命令本来要用户一条条点头：这里只放行看文件、跑 python、装包（装进临时环境）的，别的一律拒绝，都记下来。
输入 token 加起来到了 --budget 就停。
"""
import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from eval.bugfix_cases import CASES, Case                              # noqa: E402
from helpers import call, coded, coding, make_gateway                  # noqa: E402
from myagent.compaction import estimate_tokens                         # noqa: E402
from myagent.extensions.coding.box import Box                          # noqa: E402
from myagent.personal.channels import FakeChannel, Inbound             # noqa: E402
from myagent.tools import ToolError                                    # noqa: E402

BOX_ROOT, OUT = ".orbit-sandbox-bugs", ROOT / "runs" / "bugfix"
BY_HAND = "## 看过日志以后"             # 报告里这一行往后是人写的，重新生成时留着
AT_ONCE = 4                             # 几道题同时做：时间都花在等模型上
ARMS = {"box": "沙箱", "pc": "直接在电脑上"}
READS = r"(cd|dir|ls|type|cat|pwd|echo|head|tail|sort|Get-\w+|Select-\w+|Format-\w+|Out-String|Out-Null|Write-(Output|Host)|Measure-\w+|Test-Path|Set-Location|Compare-Object|git (status|diff|log|show))"
RUNS = r"(python(\.exe)?|py|pytest|pip install|python -m pip install|(Start|Wait|Receive|Stop|Remove)-Job|Start-Sleep)"
FLOW = r"(if|else|elseif|try|catch|finally|foreach|ForEach-Object|Where-Object|%|\?|@x@|x|\$[\w:?.]+)"
SAFE = re.compile(rf"^\s*(\$[\w:]+\s*=\s*)?({READS}|{RUNS}|{FLOW}|[\w.:/-]*)(\s[^`]*)?$", re.I)
BAD = re.compile(r"\b(Remove-(?!Job)|rm|ri|del|erase|rd|rmdir|move|mv|Move-|Rename-|Copy-|Clear-|New-|Set-(?!Location)|Add-|Out-File|Tee-|Invoke-|iex|iwr|irm|curl|wget|"
                 r"Start-(?!Job|Sleep)|Stop-(?!Job)|taskkill|shutdown|reg|setx|format(?!-))\b|\b(Remove-(?!Job)|Move-|Rename-|Copy-|Clear-|New-|Set-(?!Location)|Add-|Tee-|Invoke-|Start-(?!Job|Sleep)|Stop-(?!Job))|::", re.I)
UTF8 = re.compile(r"\[Console\]::\w*Encoding\s*=\s*(\[(System\.)?Text\.(UTF8)?Encoding\]::(UTF8|new\([\w$]*\))|New-Object (System\.)?Text\.UTF8Encoding)|\$OutputEncoding\s*=\s*\[(System\.)?Text\.Encoding\]::UTF8", re.I)
ELSEWHERE = re.compile(r"~[\\/]|\$HOME\b|\$env:(USERPROFILE|APPDATA|LOCALAPPDATA|HOMEPATH)|expanduser|Path\.home|\.\.[\\/]\.\.|(^|[\s\"'])\\\\\w", re.I)


def allowed(command: str, ws: Path | None = None) -> bool:
    """在用户电脑上放行哪些命令：看文件、跑 python、装包，而且只碰这道题的文件夹。引号里的先去掉，再按 ; | && 和大括号分段看，每一段都要认得。"""
    here = str(ws or "").replace("/", "\\").lower()
    for path in re.findall(r"\b[A-Za-z]:[\\/][^\s\"';|)]*", command):
        if not here or not re.sub(r"[\\/]+", r"\\", path).lower().startswith(here):
            return False
    if ELSEWHERE.search(command):
        return False
    bare = re.sub(r"\"[^\"]*\"|'[^']*'", "x", UTF8.sub("", command))
    bare = re.sub(r"\d?>&\d|\d?>\s*\$null", "", bare)
    return ">" not in bare and not BAD.search(bare) and all(SAFE.match(part) and known(part) for part in re.split(r"[;|\n{}]|&&", bare) if part.strip())


def known(part: str) -> bool:
    """这一段开头的那个词认得。"""
    return bool(re.match(rf"^\s*(\$[\w:]+\s*=\s*)?({READS}|{RUNS}|{FLOW})(?![\w-])", part, re.I) or re.match(r"^\s*\$[\w:]+\s*=\s*[\w.:/-]*\s*$", part))


class Enough(ToolError):
    """用量到了上限。是 ToolError：编码任务遇到它就停下，不会当成断网、等几分钟再试。"""

    def __init__(self, text: str, everything: bool):
        super().__init__(text)
        self.everything = everything            # 总的用完了（这题不算），还是只是这一题用完了（算没修好）


class Yes(FakeChannel):
    """替用户点头的那个人。"""

    def __init__(self, ws: Path):
        super().__init__("fake")
        self.ws, self.denied = ws, []

    async def ask_approval(self, req):
        self.asked.append(req)
        if req.tool == "shell" and not allowed(command := str(req.args.get("command", "")), self.ws):
            self.denied.append(command)
            return "deny"
        return "once"


class Route:
    """主对话写死：派出去、说一句。编码子 agent 的用 coder。顺便数 token。"""

    def __init__(self, coder, ws: Path, task: str, arm: str, budget):
        self.coder, self.ws, self.task, self.arm, self.budget = coder, ws, task, arm, budget
        self.calls = self.given = self.got = 0
        self.broke = None                       # 最近一次调用出的错；后来又通了就清掉
        self.model = getattr(coder, "model", "fake")
        self.context_window = getattr(coder, "context_window", 128_000)
        self.wrote = 0                          # 服务商报的输出 token，含思考的那部分
        getattr(coder, "_inner", coder).on_usage = lambda u: setattr(self, "wrote", u["completion_tokens"])

    async def stream(self, messages, tools, on_delta=lambda kind, text: None):
        from myagent.llm import FakeLLM
        if "coding agent" not in str(messages[0]["content"]):
            args = {"task": self.task, "workspace": str(self.ws), **({"where": "pc"} if self.arm == "pc" else {})}
            return await FakeLLM(["好了" if messages[-1]["role"] == "tool" else {"tool_calls": [call("m", "delegate_coding", **args)]}]).stream(messages, tools)
        try:
            self.budget()
            reply = await self.coder.stream(messages, tools, on_delta=on_delta)
        except Exception as e:
            self.broke = e
            raise
        self.broke = None
        self.calls += 1
        self.got, self.wrote = self.got + (self.wrote or len(json.dumps(reply.message, ensure_ascii=False)) // 2), 0
        self.given += (spent := reply.prompt_tokens or estimate_tokens([*messages, *(t if isinstance(t, dict) else t.schema() for t in tools or ())]))
        self.budget(spent)
        return reply

    async def complete(self, messages, **kw):
        return await self.coder.complete(messages, **kw) if hasattr(self.coder, "complete") else ""


def scripted(case: Case):
    """不花钱的那一遍：读一遍文件，照参考改法改，跑一下，汇报。"""
    from myagent.llm import FakeLLM
    paths = [p for p in case.files if p.endswith(".py")]
    steps = [{"tool_calls": [call(f"r{i}", "read_file", path=p) for i, p in enumerate(paths)]}]
    steps += [{"tool_calls": [call(f"e{i}", "edit_file", path=p, old_text=a, new_text=b)]} for i, (p, a, b) in enumerate(case.fix)]
    steps += [{"tool_calls": [call("t", "shell", command="python -c \"print('检查过了')\"")]}, "修好了"]
    return FakeLLM(steps)


def clear(folder: Path):
    """删掉临时目录。git 的对象文件是只读的，Windows 上要先改回来。"""
    for p in folder.rglob("*"):
        if p.is_file():
            p.chmod(0o600)
    shutil.rmtree(folder, ignore_errors=True)


def write(folder: Path, files: dict[str, str]):
    for name, text in files.items():
        p = folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


# ---------------- 判分 ----------------
class Judge:
    """藏起来的测试在单独的沙箱里跑：两边的代码都是模型写的，判分的环境也要一样。"""

    def __init__(self):
        self.lock, self.ready = asyncio.Lock(), False

    def box(self, id_):
        return Box(id_, Path("bugfix-judge"), root=BOX_ROOT)

    async def grade(self, id_: str, case: Case, ws: Path) -> tuple[bool, str]:
        import io
        import zipfile
        async with self.lock:
            if not self.ready:
                out = await self.box("judge-setup").shell("[ -f /deps/ok ] || (get-uv && uv venv -q --clear /deps/venv && uv pip install -q pytest pyyaml && touch /deps/ok)", 600)
                await self.box("judge-setup").drop()
                if not out.rstrip().endswith("[exit code 0]"):
                    raise SystemExit(f"判分用的环境没有装好：{out[-500:]}")
                self.ready = True
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for p in ws.rglob("*"):
                if p.is_file() and not {".git", "__pycache__", ".venv", ".pytest_cache"} & set(p.relative_to(ws).parts) and p.name != ".env":
                    z.writestr(p.relative_to(ws).as_posix(), p.read_bytes())
            z.writestr("test_hidden_judge.py", case.hidden)
        box = self.box(f"judge-{id_}")
        try:
            await box.put(buf.getvalue())
            out = await box.shell("timeout 60 python -m pytest -q -p no:cacheprovider test_hidden_judge.py 2>&1 | tail -15", 90)
        finally:
            await box.drop()
        return out.rstrip().endswith("[exit code 0]") and " passed" in out, out


# ---------------- 做一道 ----------------
async def solve(case: Case, arm: str, coder, judge: Judge, budget, tmp: Path) -> dict:
    n = CASES.index(case)
    home = tmp / f"{n}-{arm}"
    ws = home / f"proj{n}"
    write(ws, case.files)
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    for args in (["add", "-A"], ["commit", "-q", "-m", "start"]):
        subprocess.run(["git", "-c", "user.name=u", "-c", "user.email=u@example.com", *args], cwd=ws, capture_output=True, check=True)
    ch, route, began = Yes(ws), Route(coder, ws, case.task, arm, budget), time.time()
    gw, *_ = make_gateway(home, [], channels={"fake": ch}, morning_brief="off", evening_checkin="off", ext={"PA_WORKSPACES": str(ws)}, approval_timeout=600)
    gw.llm = route
    work = coding(gw)
    work.make_box = partial(Box, root=BOX_ROOT)
    row = {"case": case.name, "arm": arm, "model": route.model}
    try:
        gw.submit(Inbound("fake", f"{case.task}{'（直接在电脑上改，不用沙箱）' if arm == 'pc' else ''}"))
        await gw.handle(gw.inbox.get_nowait())
        await gw.main_task
        await coded(gw)
        if route.broke and not (isinstance(route.broke, Enough) and not route.broke.everything):
            raise route.broke                   # 模型服务的问题，或者总的用量到了：不能算没修好
        row["why"] = str(route.broke or "")
        if arm == "box":
            job = work.jobs.get(1)
            row |= {"state": job["state"], "why": row["why"] or job["result"].get("why", "")}
            if job["state"] == "ready":
                await gw.handle(Inbound("fake", "/编码 1 合"))
                row["merged"] = work.jobs.get(1)["state"] == "merged"
                if not row["merged"]:
                    row["why"] = ch.replies[-1][:300]
        row |= {"seconds": round(time.time() - began), "calls": route.calls, "given": route.given, "got": route.got, "asked": len(ch.asked), "denied": ch.denied}
        row["passed"], row["told"] = await judge.grade(f"{arm}-{n}", case, ws)
        logs = sorted((home / "home" / "subagents").glob("*.jsonl"))
        (OUT / "logs").mkdir(parents=True, exist_ok=True)
        for p in logs:
            shutil.copyfile(p, OUT / "logs" / f"{n}-{arm}{'' if route.model != 'fake' else '-fake'}.jsonl")
    finally:
        if arm == "box" and (job := work.jobs.get(1)):
            box = work.box(job["box"], job["ws"])
            await box.drop()
            await box.drop_deps()
        gw.memory.store.db.close()
    return row


async def dry(cases) -> int:
    """不花钱的一遍：题目有没有出错，两边走不走得通。"""
    judge, bad, sizes = Judge(), 0, {}
    tmp = Path(tempfile.mkdtemp(prefix="orbit-bugs-"))
    try:
        async def before(c):
            ws = tmp / "before" / str(CASES.index(c))
            write(ws, c.files)
            return await judge.grade(f"before-{CASES.index(c)}", c, ws)
        broken = await asyncio.gather(*(before(c) for c in cases))
        gate = asyncio.Semaphore(4)

        async def one(c, arm):
            async with gate:
                return await solve(c, arm, scripted(c), judge, lambda n=0: None, tmp)
        rows = await asyncio.gather(*(one(c, a) for c in cases for a in ARMS))
        for i, c in enumerate(cases):
            box, pc = rows[2 * i], rows[2 * i + 1]
            ok = not broken[i][0] and box["passed"] and pc["passed"]
            bad += not ok
            sizes[c.name] = box["given"], box["calls"]
            print(f"{'✓' if ok else '✗'} {c.name}：没改之前 {'过了（不对）' if broken[i][0] else '不过'}；沙箱 {'过' if box['passed'] else '不过'}（{box['seconds']} 秒，问用户 {box['asked']} 次）；"
                  f"直接在电脑上 {'过' if pc['passed'] else '不过'}（{pc['seconds']} 秒，问用户 {pc['asked']} 次{'，拒绝 ' + str(pc['denied']) if pc['denied'] else ''}）", flush=True)
            if not ok:
                print("  没改之前：", broken[i][1][-700:], "\n  沙箱：", box.get("why"), box["told"][-900:], "\n  电脑：", pc["told"][-900:])
    finally:
        clear(tmp)
    print(f"\n假模型每一步平均 {sum(g for g, _ in sizes.values()) / max(1, sum(n for _, n in sizes.values())):.0f} 输入 token（粗估，含说明和工具定义）")
    return bad


# ---------------- 真模型 ----------------
def real_model():
    from dotenv import load_dotenv
    from eval.robust import Robust
    from myagent.llm import OpenAICompatLLM
    load_dotenv(ROOT / ".env")
    return Robust(OpenAICompatLLM())


async def live(cases, arms, budget: int, once: int, model=real_model):
    OUT.mkdir(parents=True, exist_ok=True)
    path, judge, spent = OUT / "live.jsonl", Judge(), 0
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []
    done = {(r["case"], r["arm"]) for r in rows if "error" not in r}
    venv = OUT / "venv"                     # 直接在电脑上跑的那边，装包装进这里，不动用户的环境
    if "pc" in arms and not venv.is_dir():
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(venv)], check=True)     # 现成的包照样能用，不用先下载 pytest
    os.environ["PATH"] = f"{venv / 'Scripts'}{os.pathsep}{os.environ['PATH']}"
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(case, arm):
        nonlocal spent
        async with gate:
            if spent >= budget:
                return
            mine = 0

            def count(n=0):
                nonlocal spent, mine
                spent, mine = spent + n, mine + n
                if not n and (spent >= budget or mine >= once):         # 问模型之前看，不是问完再看
                    raise Enough(f"输入 token 到了上限（这一题 {mine:,}，一共 {spent:,}）", spent >= budget)
            tmp = Path(tempfile.mkdtemp(prefix="orbit-bugs-"))
            try:
                row = await solve(case, arm, model(), judge, count, tmp)
            except Exception as e:
                row = {"case": case.name, "arm": arm, "error": f"{type(e).__name__}: {str(e)[:300]}", "given": mine}
            finally:
                clear(tmp)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(f"{case.name} · {ARMS[arm]}：" + (row["error"] if "error" in row else f"{'修好了' if row['passed'] else '没修好'}，{row['calls']} 次调用，输入 {row['given']:,}，{row['seconds']} 秒，问用户 {row['asked']} 次，拒绝 {len(row['denied'])} 条")
                  + f"（一共用了 {spent:,}）", flush=True)
    await asyncio.gather(*(one(c, a) for c in cases for a in arms if (c.name, a) not in done))
    if spent >= budget:
        print("输入 token 到了总上限，先停下。加大 --budget 再跑会接着做")


def report() -> str:
    path = OUT / "live.jsonl"
    rows = {}
    for x in path.read_text(encoding="utf-8").splitlines() if path.is_file() else ():
        r = json.loads(x)
        rows[r["case"], r["arm"]] = r
    good = {k: r for k, r in rows.items() if "error" not in r}
    lines = ["# 修 bug 的 10 道题：进沙箱前后", "", "`python -m eval.bugfix --live` 生成。同一个编码子 agent、同一个模型，每道题每边只做 1 次，看的是进了沙箱有没有明显变差，不是准确的成功率。",
             "判分用做题时看不到的测试。“问用户”是要用户点头的次数，沙箱那边不含最后点“合进来”那一下。", "",
             "| 题 | 特意考什么 | 沙箱 | 直接在电脑上 | 问用户（沙箱 / 电脑） | 输入 token（沙箱 / 电脑） | 秒（沙箱 / 电脑） |", "|---|---|---|---|---|---|---|"]
    show = lambda r: "没做" if r is None else "出错" if "error" in r else "修好" if r["passed"] else "**没修好**"
    for c in CASES:
        a, b = rows.get((c.name, "box")), rows.get((c.name, "pc"))
        both = lambda k, f="{:,}": " / ".join(f.format(r[k]) if r and "error" not in r else "—" for r in (a, b))
        lines.append(f"| {c.name} | {c.why or '—'} | {show(a)} | {show(b)} | {both('asked')} | {both('given')} | {both('seconds')} |")
    for arm, name in ARMS.items():
        mine = [r for (_, x), r in good.items() if x == arm]
        if mine:
            clicks = sum(r["asked"] + bool(r.get("merged")) for r in mine)
            merges = f"，加上点“合进来”是 {clicks} 次" if arm == "box" else ""
            lines += ["", f"- {name}：做了 {len(mine)} 道，修好 {sum(r['passed'] for r in mine)} 道；平均 {sum(r['calls'] for r in mine) / len(mine):.1f} 次调用、"
                          f"{sum(r['given'] for r in mine) / len(mine):,.0f} 输入 token、{sum(r['got'] for r in mine) / len(mine):,.0f} 输出 token、{sum(r['seconds'] for r in mine) / len(mine):.0f} 秒；"
                          f"一共问用户 {sum(r['asked'] for r in mine)} 次{merges}，拒绝 {sum(len(r['denied']) for r in mine)} 条命令"]
    if (trial := OUT / "trial.jsonl").is_file():
        tried = [json.loads(x) for x in trial.read_text(encoding="utf-8").splitlines()]
        lines += ["", "正式跑之前试过一次，不算在上面：" + "；".join(f"{r['case']}（{ARMS[r['arm']]}）{show(r)}，输入 {r['given']:,}" for r in tried)
                  + "。那次放行命令的规则写错了，列文件的命令也拒绝，对直接在电脑上跑的那边不公平；改好以后两边都重做了一遍，题目和测试没有动。"]
    if missed := [r for r in good.values() if not r["passed"] and r.get("why")]:
        lines += ["", "没修好的原因：" + "；".join(f"{r['case']}（{ARMS[r['arm']]}）{r['why'][:80]}" for r in missed)]
    if errors := [r for r in rows.values() if "error" in r]:
        lines += ["", "出错没算的：" + "；".join(f"{r['case']}（{ARMS[r['arm']]}）{r['error'][:80]}" for r in errors)]
    old = (ROOT / "eval" / "bugfix_report.md").read_text(encoding="utf-8") if (ROOT / "eval" / "bugfix_report.md").is_file() else ""
    return "\n".join(lines) + "\n" + (f"\n{BY_HAND}{old.split(BY_HAND, 1)[1]}" if BY_HAND in old else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="用真模型，花钱")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--only", default="", help="题名里带这几个字的")
    ap.add_argument("--arm", choices=list(ARMS))
    ap.add_argument("--budget", type=int, default=1_500_000, help="一共最多用多少输入 token")
    ap.add_argument("--once", type=int, default=250_000, help="一道题一边最多用多少")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    cases = [c for c in CASES if args.only in c.name]
    if args.live:
        asyncio.run(live(cases, [args.arm] if args.arm else list(ARMS), args.budget, args.once))
    elif not args.report:
        t = time.time()
        bad = asyncio.run(dry(cases))
        print(f"{len(cases)} 道，{bad} 道有问题，用时 {time.time() - t:.0f} 秒")
        subprocess.run(["wsl.exe", "--exec", "bash", "-c", f"rm -rf ~/{BOX_ROOT}/boxes"], capture_output=True)
        sys.exit(bool(bad))
    if args.live or args.report:
        (ROOT / "eval" / "bugfix_report.md").write_text(report(), encoding="utf-8", newline="\n")
        print("写进 eval/bugfix_report.md")


if __name__ == "__main__":
    main()
