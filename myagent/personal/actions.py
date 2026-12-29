"""命令即工具（D57）：斜杠命令和模型工具共用一份定义。

为什么：实际用的时候，“账本里一共有多少笔了？”“把那笔撤销”“下午那个提醒怎么没响”
都答不上——模型听懂了，但这些操作只有斜杠命令，没有对应工具。“记账 23.4 洗衣液”一直能用，正是因为 ledger_add 有工具。
所以问题不在意图识别，而在“命令有、工具没有”。这里让每个可由自然语言触发的操作只定义一次：
- 模型那边生成一个 Tool（名字、描述、参数 schema、只读标记）；
- 斜杠那边由 parse(arg) 把命令参数转成同一个函数的 kwargs。
不加意图分类模型：主模型的 tool calling 就是意图理解，多一层分类违反不变量 6。

自主权档位不在这里定：只读工具自动；写操作默认“确认”，可撤销的列在 autonomy.AUTO_WRITES（测试保证两边一致）。
"""
import inspect
from dataclasses import dataclass, field
from typing import Callable

from ..tools import Tool, ToolError, params


@dataclass
class Action:
    name: str                                  # 工具名
    description: str                           # 给模型看的说明
    run: Callable[..., object]                 # 同步或 async；失败抛 ToolError
    schema: dict = field(default_factory=lambda: params([]))
    command: str | None = None                 # 所属斜杠命令（None = 只给模型用）
    parse: Callable[[str], dict | None] | None = None   # 斜杠参数 → kwargs；不认识返回 None，交给下一个
    read_only: bool = False
    auto: bool = False                         # 可撤销的写操作：应当出现在 autonomy.AUTO_WRITES 或 MEMORY_WRITES
    nl: bool = True                            # 能由自然语言触发（= 注册成工具）
    tool_guard: Callable[..., None] | None = None   # 只在模型调用时先跑的检查（失败抛 ToolError），比如核对用户原话；
                                                    # 斜杠命令的参数是用户亲手敲的，由 parse 自己校验
    describe: Callable[[dict], str] | None = None   # 审批卡片第一行（光看参数看不出后果时用）
    outside: bool = False                      # 会动数据库以外的东西（文件、别的程序），见 Tool.outside（D97）

    def tool(self) -> Tool:
        run = self.run
        if self.tool_guard is not None:
            guard, inner = self.tool_guard, self.run

            def run(**kwargs):
                guard(**kwargs)
                return inner(**kwargs)
        return Tool(self.name, self.description, self.schema, run, read_only=self.read_only, describe=self.describe, outside=self.outside)


def words(arg: str) -> list[str]:
    return arg.split()


def sub(*keys: str, build: Callable[[list[str]], dict] = lambda rest: {}):
    """常见的 parse：第一个词是 keys 之一时，用剩下的词构造 kwargs。"""
    def parse(arg: str) -> dict | None:
        w = words(arg)
        if w and w[0] in keys:
            return build(w[1:])
        return None
    return parse


def empty(arg: str) -> dict | None:
    return {} if not arg.strip() else None


class ActionRegistry:
    def __init__(self, actions=(), usage: dict[str, str] | None = None):
        self.actions: list[Action] = []
        self.usage: dict[str, str] = dict(usage or {})
        for a in actions:
            self.add(a)

    def add(self, action: Action):
        if any(a.name == action.name for a in self.actions):
            raise ValueError(f"重复的 action：{action.name}")
        self.actions.append(action)

    def remove(self, names: set[str]):
        """关掉扩展时把它登记的操作拿走（D83）。"""
        self.actions = [a for a in self.actions if a.name not in names]

    def extend(self, actions, usage: dict[str, str] | None = None):
        for a in actions:
            self.add(a)
        self.usage.update(usage or {})

    def tools(self) -> list[Tool]:
        return [a.tool() for a in self.actions if a.nl]

    def commands(self) -> set[str]:
        return {a.command for a in self.actions if a.command}

    def get(self, name: str) -> Action | None:
        return next((a for a in self.actions if a.name == name), None)

    async def call(self, name: str, /, **kwargs) -> str:
        """桌面端按钮（D71 任务页）：用户亲手点的，等同斜杠命令，直接跑同一个 run；失败抛 ToolError。"""
        a = self.get(name)
        if a is None:
            raise ToolError(f"没有这个操作：{name}")
        out = a.run(**kwargs)
        if inspect.isawaitable(out):
            out = await out
        return str(out)

    async def dispatch(self, cmd: str, arg: str) -> str | None:
        """斜杠命令：按注册顺序找第一个认得这个参数的 action；都不认识返回 None（交给网关原来的处理）。"""
        arg = arg.strip()
        for a in self.actions:
            if a.command != cmd or a.parse is None:
                continue
            try:
                kwargs = a.parse(arg)
                if kwargs is None:
                    continue
                out = a.run(**kwargs)
                if inspect.isawaitable(out):
                    out = await out
            except ToolError as e:
                return str(e)
            out = str(out)
            if not arg and cmd in self.usage:
                out += "\n" + self.usage[cmd]
            return out
        if cmd in self.usage and cmd in self.commands():
            return self.usage[cmd]
        return None


__all__ = ["Action", "ActionRegistry", "sub", "empty", "words"]
