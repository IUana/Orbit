"""审批：分级 + 任务级授权，挂在 before_tool 钩子上，循环代码不用改。

和 coding agent 一样：审批是给人确认用的，不是安全边界。真正的边界是路径护栏（文件工具出不了工作区）、
只读工具，以及“定时任务和心跳只能用只读工具”这条硬规则。
档位怎么定见 autonomy.py（D47）；这里的 *_policy 是不带 autonomy.toml 覆盖的内置档位，保留给旧调用方。
"""
import asyncio
import itertools
import json
from contextlib import nullcontext
from dataclasses import dataclass

from .autonomy import MEMORY_WRITES, Autonomy  # noqa: F401  MEMORY_WRITES 保留旧的导入路径

ASK_ALWAYS = {"write_note", "note_copy_back", "cron_add", "cron_remove", "reminder_cancel", "delegate_coding"}
_BUILTIN = Autonomy()


@dataclass
class ApprovalRequest:
    id: str
    tool: str
    args: dict
    summary: str
    allow_task_grant: bool   # 卡片上是否出现“本任务内总是允许”
    preface: str = ""        # 模型发起调用前说的那句话：不显示流式输出的渠道（飞书）要写进卡片，不然用户看不到


main_policy = _BUILTIN.policy("main")          # 只读自动；写记忆未 tainted 自动；其余确认
coder_policy = _BUILTIN.policy("coder")        # 工作区内读写文件自动，shell 确认，可授权到任务结束
proactive_policy = _BUILTIN.policy("suggest")  # cron / heartbeat：只读建议档


def summarize(name: str, args: dict, describe=None) -> str:
    text = json.dumps(args, ensure_ascii=False)
    line = f"{name} {text[:600]}{'…' if len(text) > 600 else ''}"
    if describe is not None:
        try:
            head = str(describe(args or {})).strip()
        except Exception:   # 说明只是给人看的，算不出来就只显示参数，不能因此卡住审批
            head = ""
        if head:
            return f"{head}\n{line}"
    return line


def last_words(agent) -> str:
    """这次调用所在的那条 assistant 消息里的正文。"""
    session = getattr(agent, "session", None)
    for e in reversed(getattr(session, "events", None) or []):
        if e.get("type") == "message" and e["message"].get("role") == "assistant":
            return str(e["message"].get("content") or "").strip()
    return ""


class Approvals:
    def __init__(self, timeout: float = 300.0):
        self.timeout = timeout
        self.counter = itertools.count(1)
        self.span = lambda kind, name: nullcontext()    # 网关换成 tracer.span

    def hook(self, agent, policy, channel_getter, *, task_grants=False):
        granted: set[str] = set()   # 这个 agent（一个任务）生命周期内有效

        async def before_tool(tool, args):
            decision = policy(tool, args, agent)
            decision, reason = decision if isinstance(decision, tuple) else (decision, "")
            if decision == "deny":       # 禁止优先于任务级授权：授权只能免掉“确认”，不能打开“禁止”
                return reason or "定时任务和心跳只能使用只读工具"
            if decision == "allow" or tool.name in granted:
                return None
            channel = channel_getter()
            if channel is None:
                return "没有可用的审批渠道，按拒绝处理"
            summary = summarize(tool.name, args, getattr(tool, "describe", None))
            req = ApprovalRequest(f"a{next(self.counter)}", tool.name, args, summary, task_grants,
                                  last_words(agent))
            with self.span("approval", tool.name) as sp:       # 等用户点头的时间单独记，轨迹里不算成模型慢
                try:
                    choice = await asyncio.wait_for(channel.ask_approval(req), self.timeout)
                except TimeoutError:
                    choice = "timeout"
                if sp is not None:
                    sp.set_attr("choice", choice)
            if choice == "timeout":
                return f"{int(self.timeout)} 秒内没有人审批，按拒绝处理"
            if choice == "task" and task_grants:
                granted.add(tool.name)
                return None
            return None if choice in ("once", "task") else "用户拒绝了这次调用"
        return before_tool