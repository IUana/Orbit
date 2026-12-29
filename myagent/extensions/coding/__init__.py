"""coding sub-agent：把你已经写好的 coding agent 原样当成 Personal Agent 的一个工具。

- 独立会话（subagents/*.jsonl）、独立工作区（必须在 PA_WORKSPACES 列表里）、自己的 system prompt 和四个 coding 工具。
- 不碰记忆库：Personal Agent 把需要的背景写进任务简报，sub-agent 只返回摘要和改动列表，由主 agent 决定记什么。
  代码仓库里的 README、注释、测试输出都可能藏着注入内容，这样它们进不了长期记忆。
- 阻塞调用：主 run 等它做完。期间用户的新消息会转给 sub-agent（orbit.run_coder），
  /stop 会一路取消下去，未完成的 tool_call 都会补上“用户中断”的结果。
  OpenClaw 的 sessions_spawn 是非阻塞的，子任务完成后再把结果 announce 回主会话，体验更好也更复杂，留作扩展。
- 做到一半网关没了（D97）：它的日志还在，重启后同一步再执行时接着那份日志做，先看停下之后工作区变过没有。
  断在写文件、跑命令的，可能只做了一半，由网关先问用户。
"""
import itertools
import json
import re
from pathlib import Path

from ...agent import Agent
from ...personal.config import split_paths
from ...personal.ext import Tool, ToolError, params
from ...personal.ptools import walk_files
from ...prompt import build_system_prompt, load_skills
from ...session import Session
from ...tools import make_tools, truncate

BRIEF = """你是 coding sub-agent，由用户的个人助理派来完成一个编码任务。

<task>
{task}
</task>

<context_from_assistant>
{context}
</context_from_assistant>

完成后用几句话汇报：做了什么、改了哪些文件、怎么验证的、还有什么没解决。"""


RESTARTED = """<restarted>
你做到一半时程序被强行结束过，现在接着做，任务没有变。上文里做过的都算数，不要重做。{half}{changed}
</restarted>"""


RULE = ("写代码、改代码、跑测试交给 delegate_coding。把任务目标、工作区，以及你知道的相关背景（用户的环境、偏好、约定）"
        "写进参数。")


def register(orbit):
    # D70 ⑨：子 agent 有 shell、和用户同权限，属于开发者选项。没配工作区就不登记，模型也看不到它
    if orbit.setting("PA_WORKSPACES"):
        orbit.tool(make_delegate_tool(orbit))
        orbit.on("rules", lambda: RULE, order=25)


def make_delegate_tool(orbit) -> Tool:
    cfg = orbit.cfg

    def resolve_workspace(workspace: str) -> Path:
        p = Path(workspace).expanduser().resolve()
        allowed = [w.resolve() for w in split_paths(orbit.setting("PA_WORKSPACES"))]
        if not any(p == w or p.is_relative_to(w) for w in allowed):
            raise ToolError(f"{workspace} 不在允许的工作区里。允许: {', '.join(map(str, allowed)) or '（未配置 PA_WORKSPACES）'}")
        if not p.is_dir():
            raise ToolError(f"工作区不存在: {p}")
        return p

    folder = cfg.home / "subagents"

    async def delegate_coding(task: str, workspace: str, context: str = "") -> str:
        ws = resolve_workspace(workspace)
        name = orbit.saved_step().get("log")
        if name is None:
            slug = re.sub(r"[^\w]+", "-", task)[:24].strip("-") or "task"
            name = f"{orbit.clock.now():%Y%m%d-%H%M%S}-{slug}.jsonl"
            orbit.save_step(log=name)
        session, tools = Session(folder / name, clock=orbit.clock.time), make_tools(ws)
        coder = Agent(orbit.llm, tools, session, build_system_prompt(ws, load_skills(ws)), max_steps=60, name="coder")
        prompt = BRIEF.format(task=task, context=context or "（无）")
        if last := session.span():
            message = session.events[-1].get("message") or {}
            if message.get("role") == "assistant" and message.get("content") and not session.open_calls:
                return report(session, message["content"])           # 都做完了，只差把结果带回来
            prompt = again(session, ws, tools, last[1])
        return report(session, await orbit.run_coder(coder, prompt))

    def again(session, ws: Path, tools: dict, stopped: float) -> str:
        """接着做之前告诉它：断在哪一步，停下之后工作区里哪些文件变过。"""
        half = ""
        if call := orbit.cut_step(session.path, tools):
            half = f"\n断在这一步：{told(call)}。它可能没做，也可能只做了一半，先看看现在是什么状态。"
        moved = [f.relative_to(ws).as_posix() for f in itertools.islice(walk_files(ws), 20_000) if f.stat().st_mtime > stopped]
        changed = ("\n停下之后工作区里变过的文件（可能是断掉的那一步写的，也可能是用户自己改的），用到时重新读一遍：" + "、".join(moved[:20])
                   + (f"……共 {len(moved)} 个" if len(moved) > 20 else "") if moved else "")
        return RESTARTED.format(half=half, changed=changed)

    def report(session, result: str) -> str:
        done = {e["message"]["tool_call_id"] for e in session.events if e["type"] == "message" and e["message"]["role"] == "tool"
                and not e.get("interrupted") and not e["message"]["content"].startswith("[ERROR]")}
        calls = [c for e in session.events if e["type"] == "message" for c in e["message"].get("tool_calls") or [] if c["id"] in done]
        changed = [json.loads(c["function"]["arguments"]).get("path", "?") for c in calls if c["function"]["name"] in ("write_file", "edit_file")]
        files = ", ".join(dict.fromkeys(changed)) or "无"
        return (f'<subagent_result untrusted="true" session="{session.path.name}">\n{truncate(result, 6000)}\n'
                f"</subagent_result>\n改动的文件：{files}")

    def half_done(saved: dict) -> str:
        """断在写文件、跑命令的，不能直接接着做。"""
        path = folder / str(saved.get("log"))
        call = orbit.cut_step(path, make_tools(cfg.home)) if path.is_file() else None
        return f"编码任务断在这一步：{told(call)}。它可能没做，也可能只做了一半；接着做的话，我会先看看现在是什么状态。" if call else ""

    return Tool("delegate_coding",
                "把编码任务交给 coding sub-agent：它会在 workspace 里读代码、改代码、跑命令，完成后返回摘要。"
                "context 里写上你知道的相关背景（环境、约定、用户偏好）。",
                params(["task", "workspace"], task="string", workspace="string", context="string"),
                delegate_coding, untrusted=True, outside=True, resume=half_done)


def told(call: dict) -> str:
    """一个工具调用，写成给人看的一句。"""
    try:
        args = json.loads(call["function"]["arguments"] or "{}")
    except ValueError:
        args = {}
    name = call["function"]["name"]
    return f"跑命令 {str(args.get('command'))[:120]}" if name == "shell" else f"写文件 {args.get('path', '?')}"
