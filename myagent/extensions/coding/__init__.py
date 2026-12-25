"""coding sub-agent：把你已经写好的 coding agent 原样当成 Personal Agent 的一个工具。

- 独立会话（subagents/*.jsonl）、独立工作区（必须在 PA_WORKSPACES 列表里）、自己的 system prompt 和四个 coding 工具。
- 不碰记忆库：Personal Agent 把需要的背景写进任务简报，sub-agent 只返回摘要和改动列表，由主 agent 决定记什么。
  代码仓库里的 README、注释、测试输出都可能藏着注入内容，这样它们进不了长期记忆。
- 阻塞调用：主 run 等它做完。期间用户的新消息会转给 sub-agent（orbit.run_coder），
  /stop 会一路取消下去，未完成的 tool_call 都会补上“用户中断”的结果。
  OpenClaw 的 sessions_spawn 是非阻塞的，子任务完成后再把结果 announce 回主会话，体验更好也更复杂，留作扩展。
"""
import re
from pathlib import Path

from ...agent import Agent
from ...personal.config import split_paths
from ...personal.ext import Tool, ToolError, params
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

    async def delegate_coding(task: str, workspace: str, context: str = "") -> str:
        ws = resolve_workspace(workspace)
        slug = re.sub(r"[^\w]+", "-", task)[:24].strip("-") or "task"
        session = Session(cfg.home / "subagents" / f"{orbit.clock.now():%Y%m%d-%H%M%S}-{slug}.jsonl",
                          clock=orbit.clock.time)
        coder = Agent(orbit.llm, make_tools(ws), session, build_system_prompt(ws, load_skills(ws)),
                      max_steps=60, name="coder")
        changed: list[str] = []

        def track(tool, args, result):
            if tool.name in ("write_file", "edit_file") and not result.startswith("[ERROR]"):
                changed.append(args.get("path", "?"))
            return result
        coder.on("after_tool", track)
        result = await orbit.run_coder(coder, BRIEF.format(task=task, context=context or "（无）"))
        files = ", ".join(dict.fromkeys(changed)) or "无"
        return (f'<subagent_result untrusted="true" session="{session.path.name}">\n{truncate(result, 6000)}\n'
                f"</subagent_result>\n改动的文件：{files}")

    return Tool("delegate_coding",
                "把编码任务交给 coding sub-agent：它会在 workspace 里读代码、改代码、跑命令，完成后返回摘要。"
                "context 里写上你知道的相关背景（环境、约定、用户偏好）。",
                params(["task", "workspace"], task="string", workspace="string", context="string"),
                delegate_coding, untrusted=True)
