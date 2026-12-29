"""直接在用户的电脑上跑的编码子 agent：用户点名才走这里，默认在沙箱里（work.py，D98）。

- 每条命令都要审批，工作区内读写文件自动。命令的环境变量里去掉了所有密钥，但工作区里的 .env 文件它还是读得到。
- 做到一半网关没了（D97）：它的日志还在，重启后同一步再执行时接着那份日志做，先看停下之后工作区变过没有。
  断在写文件、跑命令的，可能只做了一半，由网关先问用户。
"""
import itertools
import json
from pathlib import Path

from ...agent import Agent
from ...personal.ptools import walk_files
from ...personal.settings import BY_KEY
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
{why}任务没有变，上文里做过的都算数，不要重做。{half}{changed}
</restarted>"""


def finished(session) -> str | None:
    """这份日志已经写到最后的汇报了：返回汇报，只差把结果带回去。"""
    message = session.events[-1].get("message") or {}
    return message.get("content") if message.get("role") == "assistant" and not session.open_calls else None


def cut_at(orbit, session, tools: dict) -> str:
    call = orbit.cut_step(session.path, tools)
    return f"\n断在这一步：{told(call)}。它可能没做，也可能只做了一半，先看看现在是什么状态。" if call else ""


def told(call: dict) -> str:
    """一个工具调用，写成给人看的一句。"""
    try:
        args = json.loads(call["function"]["arguments"] or "{}")
    except ValueError:
        args = {}
    name = call["function"]["name"]
    return f"跑命令 {str(args.get('command'))[:120]}" if name == "shell" else f"请用户放行 {args.get('host', '?')}" if name == "open_site" else f"请用户同意用 {args.get('name', '?')}" if name == "use_key" else f"写文件 {args.get('path', '?')}"


async def run(orbit, log: Path, ws: Path, task: str, context: str) -> str:
    session, tools = Session(log, clock=orbit.clock.time), make_tools(ws, BY_KEY)
    coder = Agent(orbit.llm, tools, session, build_system_prompt(ws, load_skills(ws)), max_steps=60, name="coder")
    prompt = BRIEF.format(task=task, context=context or "（无）")
    if last := session.span():
        if text := finished(session):
            return report(session, text)
        prompt = RESTARTED.format(why="你做到一半时程序被强行结束过，现在接着做。", half=cut_at(orbit, session, tools), changed=moved(ws, last[1]))
    return report(session, await orbit.run_coder(coder, prompt))


def moved(ws: Path, since: float) -> str:
    """停下之后工作区里哪些文件变过。"""
    names = [f.relative_to(ws).as_posix() for f in itertools.islice(walk_files(ws), 20_000) if f.stat().st_mtime > since]
    return ("\n停下之后工作区里变过的文件（可能是断掉的那一步写的，也可能是用户自己改的），用到时重新读一遍：" + "、".join(names[:20])
            + (f"……共 {len(names)} 个" if len(names) > 20 else "") if names else "")


def wrap(session, result: str) -> str:
    return f'<subagent_result untrusted="true" session="{session.path.name}">\n{truncate(result, 6000)}\n</subagent_result>\n'


def report(session, result: str) -> str:
    done = {e["message"]["tool_call_id"] for e in session.events if e["type"] == "message" and e["message"]["role"] == "tool"
            and not e.get("interrupted") and not e["message"]["content"].startswith("[ERROR]")}
    calls = [c for e in session.events if e["type"] == "message" for c in e["message"].get("tool_calls") or [] if c["id"] in done]
    changed = [json.loads(c["function"]["arguments"]).get("path", "?") for c in calls if c["function"]["name"] in ("write_file", "edit_file")]
    return f"{wrap(session, result)}改动的文件：{', '.join(dict.fromkeys(changed)) or '无'}"


def half_done(orbit, log: Path) -> str:
    """断在写文件、跑命令的，不能直接接着做：那是用户真实的文件。"""
    call = orbit.cut_step(log, make_tools(orbit.home)) if log.is_file() else None
    return f"编码任务断在这一步：{told(call)}。它可能没做，也可能只做了一半；接着做的话，我会先看看现在是什么状态。" if call else ""
