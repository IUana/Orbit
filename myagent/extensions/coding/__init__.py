"""coding sub-agent：把写好的 coding agent 当成 Personal Agent 的一个工具，默认在沙箱里的副本上做（D98）。

- 独立会话（subagents/*.jsonl）、独立工作区（必须在 PA_WORKSPACES 列表里）、自己的 system prompt 和 coding 工具。
- 不碰记忆库：Personal Agent 把需要的背景写进任务简报，sub-agent 只返回摘要和改动列表，由主 agent 决定记什么。
  代码仓库里的 README、注释、测试输出都可能藏着注入内容，这样它们进不了长期记忆。
- 沙箱里的派出去就返回，在后台一次做一件，对话照常聊；用户点名直接在电脑上跑的（direct.py）还是等它做完：它的每条命令都要用户当场点头。

work.py 沙箱里做一件的全过程和排队 · pack.py 带什么进去 · box.py 和 linux/ 本机的沙箱 · cloud.py 云端的（E2B）· merge.py 合回来 · jobs.py 账本 · view.py 给用户看的话 ·
direct.py 用户点名时直接在电脑上跑（以前的做法）· snippet.py 聊天时跑一小段 Python 的工具 · desktop/ 任务页的“编码”一栏、卡片里的图。
"""
import re
from pathlib import Path

from ...personal.config import split_paths
from ...personal.ext import Action, Tool, ToolError, params
from ...tools import External
from . import direct, view
from .pack import pick
from .snippet import Snippets
from .work import LIMIT, NO_CLOUD, Work

RULE = ("写代码、改代码、跑测试交给 delegate_coding。把任务目标、工作区，以及你知道的相关背景（用户的环境、偏好、约定）写进参数。"
        "它在沙箱里的一份副本上做，派出去就返回，在后台跑：告诉用户编号，接着聊别的，不要等、不要反复查。"
        "做完用户会收到结果卡片，点了“合进来”才写进原项目，合进去、撤销只能由用户点。用户问做到哪了、做了什么，用 coding_jobs；"
        "用户要给正在做的补一句、要它停，用 coding_change；看完结果想再改几处、停下的想接着做，用 delegate_coding 填 job。"
        "where 平时不填；用户点名放到云端（E2B）跑才设成 cloud，点名直接在电脑上跑才设成 pc。")
# 用户点名不用沙箱的说法。由代码核对，模型不能替用户决定
DIRECT = re.compile(r"(不要?|别|不用|不进|不走|关掉|跳过|绕过)\S{0,4}沙箱|直接(在|动|改|跑|用)\S{0,6}(电脑|本机|本地|原项目|原文件|原目录|Windows)"
                    r"|在(我的?|这台)?(电脑|本机|本地|Windows)上?\s?(直接)?(跑|改|做|测|运行)", re.I)


# 点名放到云端的说法：项目会传到别人的服务器上，一样由代码核对
CLOUD = re.compile(r"(在|放|丢|派|传|送|用|上|去|到)\S{0,4}(云端|云上|云里|云沙箱|云虚拟机|E2B)|云端(跑|做|改|沙箱)|\bE2B\b", re.I)
NOT_CLOUD = re.compile(r"(不|别).{0,5}(云|E2B)", re.I)


def register(orbit):
    work, on = Work(orbit), bool(orbit.setting("PA_WORKSPACES"))
    if on:          # D70 ⑨：开发者选项。没配工作区就不登记，模型也看不到它；以前的结果照样能看能合
        orbit.tool(make_delegate_tool(orbit, work))
        orbit.action(Action("coding_jobs", "查在沙箱里做的编码任务：做到哪了、排在第几、做完的改了什么。填 job 看一件的详情，不填看全部。",
                            work.about, params([], job="integer"), read_only=True))
        orbit.on("rules", lambda: RULE, order=25)
    orbit.action(Action("coding_change", "正在做、排着队的编码任务：say 把用户补的一句转给它（text 原样摘用户的话），stop 停下来（副本留着，还能接着做）。job 不填就是正在做的那件。",
                        work.change, params(["action"], action={"type": "string", "enum": ["say", "stop"]}, job="integer", text="string"),
                        command="/编码", parse=parse_change, auto=on, nl=on, tool_guard=work.heard))
    snippets = Snippets(orbit, work.make_box)
    orbit.tool(snippets.tool(), auto=True)      # 不看有没有填工作区：它碰不到用户的项目
    orbit.card("coding_made", snippets.on_card)
    orbit.request(["coding_made"], snippets.request)
    orbit.command("/编码", work.command)
    orbit.card("coding_job", work.on_card)
    orbit.on("page", lambda name: {"coding": work.rows()} if name == "tasks" else None)
    orbit.request(["coding_now", "coding_diff", "coding_act"], work.request)
    orbit.on("startup", work.startup)
    orbit.on("evening", work.evening)

    async def clean():
        snippets.clean()
        await work.clean()
    orbit.job("coding-clean", clean, kind="daily", at="04:20", quiet=True)
    if orbit.opened:            # 中途重新加载的：接着做停下的那件
        work.wake()


def parse_change(arg: str) -> dict | None:
    """/编码 3 停 · /编码 3 说 顺便把 README 也改了"""
    m = re.fullmatch(r"(\d+)\s+(停|停下|说\s*(.*))", arg.strip(), re.S)
    return m and {"job": int(m[1]), "action": "say" if m[2].startswith("说") else "stop", "text": m[3] or ""}


def make_delegate_tool(orbit, work: Work) -> Tool:
    folder = orbit.home / "subagents"

    def resolve_workspace(workspace: str) -> Path:
        p = Path(workspace).expanduser().resolve()
        allowed = [w.resolve() for w in split_paths(orbit.setting("PA_WORKSPACES"))]
        if not any(p == w or p.is_relative_to(w) for w in allowed):
            raise ToolError(f"{workspace} 不在允许的工作区里。允许: {', '.join(map(str, allowed)) or '（未配置 PA_WORKSPACES）'}")
        if not p.is_dir():
            raise ToolError(f"工作区不存在: {p}")
        return p

    def said() -> list[str]:
        return [t["text"] for t in orbit.session.user_turns()[-3:]]

    def check_cloud(ws: Path, job: int | None):
        """能不能放到云端：用户点过名、填过密钥。"""
        if job and (old := work.jobs.get(job)):
            if old["cloud"]:            # 已经在上面了，接着改不用再说一遍
                return
            raise ToolError(f"编号 {job} 的副本在本机，不能中途换到云端。在本机接着做，或者不填 job 重新派一件。")
        if not any(CLOUD.search(t) and not NOT_CLOUD.search(t) for t in said()):
            raise ToolError("用户没有说过要放到云端跑，不能用 cloud。用本机的沙箱做；非要云端不可的，先问用户。")
        if not orbit.setting("E2B_API_KEY"):
            raise ToolError(NO_CLOUD)

    async def delegate_coding(task: str, workspace: str, context: str = "", where: str = "sandbox", job: int | None = None) -> str:
        ws, saved = resolve_workspace(workspace), orbit.saved_step()
        if where == "cloud" and not saved.get("ask"):
            check_cloud(ws, job)
        if where != "pc":           # 拿不准就是沙箱：存着的进度不全，也只会在沙箱里重来，不会跑到用户的电脑上
            return work.start(ws, task, context, job, where == "cloud")
        if not saved.get("pc"):
            if not any(map(DIRECT.search, said())):
                raise ToolError("用户没有说过要直接在电脑上跑，不能用 pc。用沙箱做；沙箱里做不了的，先问用户要不要直接在电脑上跑。")
            slug = re.sub(r"[^\w]+", "-", task)[:24].strip("-") or "task"
            saved = {"log": f"{orbit.clock.now():%Y%m%d-%H%M%S}-{slug}.jsonl"}
            orbit.save_step(**saved, pc=True)
        return External(await direct.run(orbit, folder / saved["log"], ws, task, context))

    def about(args: dict) -> str:
        task, ws = str(args.get("task") or ""), resolve_workspace(str(args.get("workspace") or ""))
        if args.get("where") == "pc":
            return (f"直接在你的电脑上跑，不进沙箱：{' '.join(task.split())[:80]}\n项目：{ws}\n每条命令都会再问你一次。"
                    "命令看不到 Orbit 的密钥，但读得到这个文件夹里的 .env 这类文件。")
        if args.get("where") == "cloud":
            check_cloud(ws, args.get("job"))
        if old := args.get("job") and work.jobs.get(args["job"]):
            return view.again(old, task, LIMIT)
        return view.opening(task, ws, pick(ws), work.jobs.sites(ws), work.jobs.all_keys().get(str(ws), {}), LIMIT, args.get("where") == "cloud")

    def half_done(saved: dict) -> str:
        """派到沙箱里的只是记了一笔账，断在哪都能放心重来。"""
        return direct.half_done(orbit, folder / str(saved["log"])) if saved.get("pc") else ""

    return Tool("delegate_coding",
                "把编码任务交给 coding sub-agent：它在沙箱里的一份项目副本上读代码、改代码、跑命令，在后台做，这里马上返回一个编号；改动由用户看过再合进原项目。"
                "workspace 是具体那个项目的文件夹。context 里写上你知道的相关背景（环境、约定、用户偏好）。"
                "job：在编号几的那份还没合的结果上接着改，或者让停下的那件接着做。where：sandbox（默认，本机的沙箱）；cloud 是 E2B 的云端虚拟机，pc 是直接在用户的电脑上跑、当场等它做完，这两样只有用户点名才能用。",
                params(["task", "workspace"], task="string", workspace="string", context="string",
                       where={"type": "string", "enum": ["sandbox", "cloud", "pc"]}, job="integer"),
                delegate_coding, outside=True, resume=half_done, describe=about)
