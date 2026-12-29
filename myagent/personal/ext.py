"""扩展接口（D83）：底座不认识任何具体功能，由功能自己来登记。

一个扩展 = 一个目录：
    extension.toml   清单：名字、说明、命令、配置文件、依赖。只读它不运行代码，所以没启用的扩展也能列出来
    __init__.py      register(orbit)：用 orbit.action / tool / command / card / on / job / request 登记

两个来源：自带的在 myagent/extensions/，开关是 PA_MODULES；用户自己写的在 PA_HOME/extensions/，要用户看过清单、
带着内容指纹亲手启用（/ext enable），文件变了就停用，等重新确认。
本地扩展的代码跑在网关进程里，和用户同权限：审批只管得住“模型调它的工具”，管不住代码本身，所以信任放在启用这一步，
而且只有斜杠命令能启用，没有对应的模型工具——被注入的内容不能替用户开扩展。

写扩展需要的名字都能从这里导入：from myagent.personal.ext import Action, Tool, ToolError, empty, params, sub
"""
import asyncio
import hashlib
import importlib
import importlib.util
import inspect
import logging
import os
import sys
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from ..llm import OpenAICompatLLM
from ..session import Session
from ..tools import Tool, ToolError, params
from . import goals, rules
from .actions import Action, empty, sub
from .manifest import ExtensionError, Manifest, bundled, scan
from .modules import dump
from .scheduler import Job
from .settings import BY_KEY
from .telemetry import attach_usage_recorder

__all__ = ["Action", "Section", "Tool", "Turn", "ToolError", "params", "empty", "sub", "ExtensionError", "ExtensionHost", "bundled"]
log = logging.getLogger("myagent.ext")

BUNDLED_PACKAGE = "myagent.extensions"
TRUST_KV = "ext_trust"                       # {本地扩展名: 用户确认时的内容指纹}

# 事件 → 处理函数的样子。名字写错在登记时就报错，不会悄悄不触发。标了“可以 async”的可以写成协程
EVENTS = {
    "morning": "fn() → 早报里的一段（Markdown 或 Section），没有就 None；可以 async",
    "evening": "fn() → 晚间消息里的一段（Markdown 或 Section），没有就 None；可以 async",
    "agenda": "fn() → [Markdown 行]，早报“今日日程与待办”里的几行；可以 async",
    "plan": "fn() → [{kind, title, detail, ref_id}]，今天可以做的事，早报按空闲时间取前几件",
    "urgent": "fn() → [{text, source, sent, spare?}]，24 小时内的急事；占第 3 条主动消息配额，发出后调 sent()。"
              "spare：不算急，这次已经发过别的就不发",
    "day": "fn() → {events, free_hours, max_block_hours}，今天的日程和空闲时间；可以 async",
    "home": "fn() → [{space, icon, text, page, ts?}]，桌面端顶栏和空白页的摘要",
    "page": "fn(name) → {字段: 数据}，桌面端 tasks（任务页）或 profile（我的画像）里自己那部分，不相干的返回 None",
    "rules": "fn() → system prompt 里“规则”那一节的一条，没有就 None；只能是固定的话，每轮会变的不能放（不变量 2）",
    "prompt": "fn() → system prompt 里单独的一节，比如启用了的 Skill 名单；同样不能每轮变",
    "turn_start": "fn(turn) → 一轮对话开始，返回要带给模型的一段，没有就 None；turn 见 Turn；可以 async",
    "guard": "fn(tool, args) → 不让调的理由，放行就 None；主对话里每次调工具之前问，在审批前面。出错当作不让调",
    "footer": "fn(turn) → 跟在这条回复下面的一段（turn.reply 是回复），不进会话日志",
    "notes": "fn(session) → {轮次: 文本}，重新打开历史会话时，补回当时用 footer 跟在回复下面的话",
    "turn_end": "fn(turn)，一轮结束，出错和被中断的也算（看 turn.error）",
    "plain": "fn(text) → True：这句话办的事用不着长期记忆（比如记一笔账），这一轮就不带；拿不准就别说 True",
    "recall": "fn(text, lead) → 跟着这句话一起带给模型的一段；lead：这句话以哪边为主，study / life / both / None",
    "said": "fn(turns, source, side)，一轮结束后读用户原话（不含召回块和工具输出），在后台跑；可以 async",
    "archive": "fn(session, text, side)，一段会话收尾时整理用；在后台跑，可以 async",
    "suggest": "fn(turn) → [{key, text, command, accept}]，回复后可以顺带提一句的建议；turn：{text, events, lead}",
    "occupied": "fn() → {what, cancel}，正在进行的引导式活动（测验、复盘访谈），同一时间只能有一个",
    "judged": "fn(conclusion) → 用户要记的这个决定以前单独判断过：{topic, judgment_id, category, text}，没有就 None；可以 async",
    "export": "fn(space) → {key, title, rows, lines}，导出记忆时一起带走的数据：rows 进 json，lines 是给人读的 Markdown 行",
    "paper_read": "fn(paper)，读好一篇论文，或用户在论文页要某个扩展接着用；接手了就返回 True。paper：{key, no（编号）, title, short, url, note_path, "
                  "want（点名要哪个扩展，空的是刚读好）, outline（笔记正文）, points（每条要点 {text, hit}）, paragraphs（原文段落，外部内容，只能给隔离分读器）, point(raw)（核对 {text, quote}，对不上给 None）}",
    "ledger_link": "fn(ts) → 这一天的账关联到哪个事项的 id，没有就 None",
    "running": "fn() → [places.Place]，照着用户的安排还在跑的东西（学习路径、关注话题）。他改了主意时一起查一遍；key 用 `类别:编号`",
    "restore": "fn(key, data) → 把停掉、改掉的一处放回原样；不是自己的返回 None",
    "startup": "fn()，网关起来以后在后台跑一次；可以 async",
}


@dataclass
class Turn:
    """主对话的一轮：从用户说话到回复发出去。"""
    text: str
    from_user: bool                                   # False：系统替用户发起的，比如 /复盘 的访谈说明
    session: object                                   # 会话日志；这一轮的记录是 session.events[start:]
    start: int
    reply: str = ""
    error: str | None = None                          # 没跑完的原因，"cancelled" 是用户中断


LAST = 100      # 早晚报里没给 order 的段落排在这里；本地扩展不能排得比这更前


@dataclass
class Section:
    """早晚报里的一段。只有文字的直接返回字符串就行。"""
    text: str = ""
    elements: list = field(default_factory=list)      # 飞书卡片里跟在正文后面的内容（按钮）
    record: dict = field(default_factory=dict)        # {名字: [条目]}，和这份早报一起存下来，晚上回顾和评测用
    sent: object = None                               # fn()，真的发出去之后才调用：记“这条已经提过了”；可以 async


def code_files(path: Path) -> list[Path]:
    """扩展目录里的全部文件。__pycache__ 是运行时生成的，不算；指向别处的链接不收，那边改了这里看不出来。"""
    root, out = path.resolve(), []
    for p in sorted(path.rglob("*")):
        if "__pycache__" in p.relative_to(path).parts:
            continue
        if p.resolve() != root / p.relative_to(path):
            raise ExtensionError(f"{p.relative_to(path)} 是指向别处的链接，扩展目录里只能放普通文件")
        if p.is_file():
            out.append(p)
    return out


def fingerprint(path: Path) -> str:
    """文件名 + 内容的指纹：用来发现“启用以后被改过”，不是沙箱。"""
    h = hashlib.sha256()
    for p in code_files(path):
        for part in (p.relative_to(path).as_posix().encode(), p.read_bytes()):
            h.update(len(part).to_bytes(8, "big") + part)
    return h.hexdigest()


class ExtensionAPI:
    """register(orbit) 里的 orbit：登记的东西先记在这里，整个 register 跑完、检查通过才接进网关。"""

    def __init__(self, gw, manifest: Manifest, opts: dict):
        self._gw, self.manifest, self.opts = gw, manifest, opts      # opts：测试和评测注入假数据源
        self.cfg, self.home, self.clock = gw.cfg, gw.cfg.home, gw.clock
        self.memory, self.store = gw.memory, gw.memory.store
        self.online = gw.online                                      # 只有真的网关是 True；测试和评测里不许联网
        self.data = gw.cfg.home / "ext_data" / manifest.name         # 要写文件就写这里，别写扩展目录（指纹会变）
        self.reminders = gw.reminders                                # 用户的提醒和定时任务：增删都走它（D56）
        self.actions: list[Action] = []
        self.tools: list[Tool] = []
        self.commands, self.cards, self.toasts, self.spaces, self.requests = {}, {}, {}, {}, {}
        self.says: dict[str, object] = {}                            # {"/命令": 改写成一句普通的话}
        self.usage: dict[str, str] = {}                              # {"/命令": 用法}，敲错参数时回这个；不写就用清单里的说明
        self.aliases: set[str] = set()
        self.goals: dict[str, goals.Template] = {}
        self.goal_runs: dict[str, object] = {}
        self.occasions: dict[str, rules.Occasion] = {}
        self.slow: set[str] = set()
        self.auto: set[str] = set()
        self.not_memory: set[str] = set()
        self.handlers = defaultdict(list)                            # 事件 → [(order, fn)]
        self.jobs: list[tuple[Job, object]] = []
        self.setup: dict[str, dict] = {}                             # 首启向导里多问的问题
        self.channels: list = []                                     # 渠道：手机入口这类
        self.asides: set = set()                                     # 正在后台跑的长活（run_aside）

    # 模型每次用的时候再取：主模型能调工具；bg 做后台整理；quarantine 是唯一可以读外部原文的（不变量 7）
    llm = property(lambda self: self._gw.llm)
    bg_llm = property(lambda self: self._gw.memory.llm)
    quarantine_llm = property(lambda self: self._gw.quarantine_llm)
    tracer = property(lambda self: self._gw.tracer)
    opened = property(lambda self: self._gw.opened)                  # 网关已经跑起来了：现在是中途加载的
    session = property(lambda self: self._gw.main_agent().session)   # 当前主会话；用户原话用 session.user_turns() 取（不变量 3）

    def session_name(self) -> str:
        """当前主会话的文件名；还没有主会话就是 none（定时任务里不用为了问个名字新建一个）。"""
        return self._gw.main.session.path.name if self._gw.main else "none"

    def tool_catalog(self) -> dict[str, str]:
        """现在注册了的全部工具：{名字: 说明}。"""
        return {name: t.description for name, t in self._gw.tools.items()}

    def knows(self, command: str) -> bool:
        """这条命令现在能不能用：要提到别的扩展的命令之前先问一声。"""
        return any(c["cmd"] == command for c in self._gw.command_catalog())

    def last_said(self) -> str:
        """用户最近一句原话：核对“用户到底说了什么”用，召回块和工具输出不算。"""
        return self._gw.last_said()

    def action(self, action: Action, *, space: str | None = None, not_memory: bool = False):
        """一份定义同时当模型工具和斜杠命令（D57）。not_memory：用了它的那一轮不抽取长期记忆（账目不是记忆，不变量 11）。
        会动数据库以外的东西（写文件、跑命令）的，要写 outside=True：做到一半程序没了，重启后不能直接重做（D97）。"""
        action.outside |= not self.manifest.is_bundled      # 本地扩展动了什么这里不知道，一律当作查不出做没做完
        self.actions.append(action)
        self._mark(action.name, action.auto, space)
        if not_memory:
            self.not_memory.add(action.name)

    def tool(self, tool: Tool, *, auto: bool = False, space: str | None = None):
        """只给模型用的工具。auto：可撤销的写操作，不用审批；space：用了它的那一轮记忆归哪边。"""
        tool.outside |= not self.manifest.is_bundled
        self.tools.append(tool)
        self._mark(tool.name, auto, space)

    def _mark(self, name, auto, space):
        if auto and self.manifest.is_bundled:         # 本地扩展标了也不算：写操作一律要审批
            self.auto.add(name)
        if space:
            self.spaces[name] = space

    def command(self, name: str, handler, *, alias: str | None = None, say=None):
        """斜杠命令：handler(arg, channel) → 回复，可以 async。同名命令的 Action 先认参数，都不认识才到这里。
        say(arg) → 一句话：这种写法其实是要和主 agent 说话（/判断 <问题>），就当用户说了这句；不是就返回 None。"""
        self.commands[name] = handler
        if say:
            self.says[name] = say
        if alias:
            self.commands[alias] = handler
            self.aliases.add(alias)

    def card(self, kind: str, handler, *, toasts: dict | None = None):
        """卡片按钮：handler(value) → {"text": 给用户看的一句话} / {"discarded": bool} / None（草稿不在了）。
        value 里的 channel 是从哪个渠道点的，还要接着发卡片就传给 show_card。要读写很多文件的写成 async，做完才告诉用户结果。
        toasts：{action: 一句话}，结果点下去就知道的，飞书弹这一句就够了，不再补发消息；
        个别时候还得多说一句的，返回值里带上 "tell": True。"""
        self.cards[kind], self.toasts[kind] = handler, toasts or {}

    def on(self, event: str, fn, *, order: int = LAST):
        """order：同一个事件里谁先谁后，小的在前。版面归底座管，扩展只说自己这一段排在哪。"""
        if event not in EVENTS:
            raise ExtensionError(f"没有 {event} 这个事件，可用：{'、'.join(EVENTS)}")
        self.handlers[event].append((order if self.manifest.is_bundled else max(order, LAST), fn))

    def job(self, id_: str, fn, **when):
        """定时任务：到点跑 fn()，可以 async。when 和 scheduler.Job 的字段一样（kind、at、days、minutes、quiet……）。"""
        self.jobs.append((Job(name=id_, prompt="", handler=id_, builtin=True, id=id_, **when), fn))

    def request(self, kinds, handler, *, slow: bool = False):
        """桌面端页面的请求：handler(msg) → 回复，type 不写就和请求的一样。参数不对就抛 ValueError / ToolError，文本给用户看。
        可以 async。slow：要联网的，另起任务跑，页面断开就取消，所以只能是只读的。"""
        self.requests.update({k: handler for k in kinds})
        if slow:
            self.slow |= set(kinds)

    def goal_template(self, name: str, template: goals.Template, *, run=None):
        """一种目标（D73）。run(goal) → 一句话：用户要求现在跑一轮；没有就不支持。"""
        self.goals[name] = template
        if run:
            self.goal_runs[name] = run

    def occasion(self, key: str, label: str, when: str, *, chat: bool = True, words: str = ""):
        """多一种能定规则的场合（D89），比如“记账”。when 给模型看：什么话归这里。chat：由对话模型照做；
        words="optional" / "required"：能带 / 必须带屏蔽词，由你自己用 rules.allowed(store, key, 条目) 拿掉含这些词的。"""
        self.occasions[key] = rules.Occasion(label, when, chat, words)

    def setting(self, key: str) -> str:
        """清单 [settings] 里的设置项现在的值；没填就是默认值，没有默认值是空字符串。用的时候再取，用户随时会改。"""
        return self.cfg.ext.get(key) or BY_KEY[key].default

    def save_setting(self, key: str, value: str):
        """扩展自己改自己的设置项（比如配对成功后记下绑定的人），写进用户的设置文件。不重新加载，下次 setting() 就是新值。"""
        if key not in self.manifest.settings:
            raise ExtensionError(f"{key} 不是这个扩展的设置项")
        self._gw.settings.update({key: value})
        self.cfg.ext[key] = value

    def channel(self, ch):
        """多一个和用户说话的入口（方法见 channels/__init__.py）。只有自带扩展能登记：渠道收到的话就是用户说的，还能替用户点审批。"""
        if not self.manifest.is_bundled:
            raise ExtensionError("只有自带扩展能登记渠道")
        self.channels.append(ch)

    def setup_question(self, key: str, label: str, example: str, save):
        """首启向导“关于你”那一步多问一句。用户填了、确认写入时才调 save(text)，不合适就抛 ValueError。"""
        self.setup[key] = {"key": key, "label": label, "example": example, "save": save}

    def switch(self, name: str) -> bool:
        """PA_MODULES 里的这个名字现在开着吗：清单 [switches] 里能单独关掉的部分，或者整个扩展。"""
        return self._gw.ext.on(name)

    async def call(self, action: str, /, **kwargs) -> str:
        """用户在页面上点了按钮：等同敲斜杠命令，跑同一个 Action，不再弹审批。"""
        return await self._gw.actions.call(action, **kwargs)

    def ask(self, event: str, *args) -> list:
        """问一遍登记了这个事件的扩展，空的不要。"""
        return self._gw.ext.collect(event, *args)

    def page(self, name: str) -> dict:
        """各扩展在这个页面里的数据合在一起。"""
        return self._gw.ext.page(name)

    def plan(self) -> list[dict]:
        """今天可以做的事，和早报用同一份排序。"""
        return self._gw.plan_candidates()

    def permission(self) -> str:
        """现在的全局权限模式：standard / ask / readonly（D71 ⑧）。"""
        return self._gw.autonomy.permission()

    def own_llm(self, prefix: str):
        """单独给这个功能配的模型（设置里的 <prefix>_*，接口和密钥没填就沿用对话模型的）。没配模型名返回 None。"""
        if not self.online or not os.environ.get(f"{prefix}_MODEL_ID"):
            return None
        llm = OpenAICompatLLM(prefix=prefix)
        attach_usage_recorder(llm, self.store, "main")
        return llm

    async def tell(self, text: str, source: str, *, keep: bool = False, not_memory: bool = False) -> bool:
        """用户要的结果办好了，发给他：不占主动消息配额，也不看安静时段（D56）。返回发出去了没有。
        keep：没发出去也记进对话，用户打开就能看到；not_memory：这段话不是关于用户的事实，整理记忆时跳过。"""
        ok, _ = await self._gw.delivery.user(text, source, not_memory=not_memory)
        if not ok and keep:
            self._gw.note(f"提醒 · {source}", text, not_memory=not_memory)
        return ok

    def busy(self) -> bool:
        return self._gw.busy()

    def check_free(self, then: str):
        """引导式活动（测验、复盘访谈、画像引导）同一时间只能有一个：已经有别的在进行就抛 ToolError。"""
        self._gw.check_free(then, skip=self.manifest.name)

    def kickoff(self, guide: str):
        """命令回复之后由主 agent 接着往下聊。guide 是给它的说明，进会话日志、不算用户原话。"""
        self._gw.kickoff = guide

    def drop_cards(self, preview_ids: set[str]):
        """这几份预览作废了：还在排队的卡片不再发。"""
        self._gw._drop_cards(preview_ids)

    def spawn(self, coro, name: str):
        """放到后台跑，不挡这条回复。出错由网关记日志。"""
        return self._gw.spawn(coro, name=name)

    def run_aside(self, coro, name: str):
        """很久的后台活（编码），和对话各跑各的。网关要关、这个扩展要关掉或重新加载时会被取消，所以进度要随时存好；
        网关起来（startup）、扩展中途重新加载（register 时 orbit.opened 为真）之后，由你自己接着做。"""
        task = self._gw.spawn(coro, name=name, fresh=True)
        self.asides.add(task)
        task.add_done_callback(self.asides.discard)
        return task

    def asked_from(self) -> str:
        """这一轮、这条命令是从哪个渠道来的。后台做完了，结果经 bring 送回那边。"""
        return self._gw.asked_from() or "local"

    def bring(self, card: dict, text: str, to: str):
        """后台的活做完了，把卡片送给用户：发到派活的那边（to 是当时的 asked_from），那边现在没人就等有地方可发。存着，不会丢。"""
        self._gw.recovery.bring(card, text, to)

    def note(self, text: str):
        """补一句进主对话，只给模型看，接着聊时它知道有这回事。它不会被当成外部内容，所以不能带文件名、命令这些从外面来的话。"""
        self._gw.note(self.manifest.title, text, not_memory=True, aside=True)

    async def show_card(self, card: dict, text: str, *, channel: str | None = None) -> bool:
        """把预览卡发给发起这一轮的渠道（跟在回复后面）。渠道不支持或发送失败返回 False，由调用方改发文字。"""
        return await self._gw._show_card(card, text, channel=channel)

    async def run_coder(self, agent, prompt: str, *, sealed: bool = False, aside: bool = False) -> str:
        """跑一个能改文件、有 shell 的子 agent：工作区内读写自动放行，其他操作逐条审批。
        sealed：它的每个工具都在沙箱里执行、碰不到这台电脑，不逐条问。跑的时候用户的新消息转给它，/stop 会把它一起停掉。
        aside：在 run_aside 里跑，和对话互不相干（只给 sealed 的）。"""
        sealed = sealed and self.manifest.is_bundled
        return await self._gw.run_coder(agent, prompt, sealed=sealed, aside=aside and sealed)

    def forget_steps(self, session: str):
        """aside 的子 agent 不会再接着跑了：它每一步做没做完的记录删掉。自己跑完的不用管；跑完了、还没删就断掉的，和用户不要了的，要调。"""
        self._gw.steps.clear_aside(session)

    async def ask_user(self, what: str, detail: str, *, yes: str = "允许", always: str = "", to: str = "") -> str:
        """当场问用户一句，等他点：返回 yes / always / no。没人点、发不出去都算 no。always：多一个按钮，是什么意思由你定。
        to：后台的活要问的，写派活的那边（当时的 asked_from），问到现在开着的窗口或手机上。"""
        labels = {"once": yes, "deny": "拒绝", **({"task": always} if always else {})}
        ch = self._gw.channels.get(self._gw.recovery.place(to)) if to else None
        choice = await self._gw.approvals.ask(what, detail, labels, ch or self._gw.approval_channel(), aside=bool(to))
        return {"once": "yes", "task": "always"}.get(choice, "no")

    def saved_step(self) -> dict:
        """正在执行的这个工具，上次断掉之前用 save_step 存下的进度；第一次做就是空的。"""
        return self._gw.steps.saved()

    def save_step(self, **data):
        """时间长的工具随手存下自己的进度：程序被强行结束，重启后同一步再执行时从 saved_step 取回来接着做，不用从头来。
        只存编号、路径和参数这类能写成 JSON 的；这一轮结束就删。已经动了文件的，再给 Tool.resume，说清断在哪里就不能放心接着做。"""
        self._gw.steps.save(**data)

    def cut_step(self, path: Path, tools: dict) -> dict | None:
        """子 agent 的日志停在哪个工具调用上，而且可能只做了一半；没有就是 None。"""
        return self._gw.steps.half(Session(path), tools)

    def emit(self, type_: str, data: dict):
        """把子 agent 的进度事件转给发起这一轮的渠道。"""
        self._gw.forward_event(type_, data)


class ExtensionHost:
    def __init__(self, gw, opts: dict | None = None):
        self.gw, self.opts = gw, opts or {}
        self.local_dir = gw.cfg.home / "extensions"
        self.loaded: dict[str, ExtensionAPI] = {}
        self.problems: dict[str, str] = {}            # 没加载成的原因，/ext 里看
        self.bad: dict[str, str] = {}                 # 清单读不了的，每次扫描重新算
        self.auto: set[str] = set()                   # 不用审批的工具名；和 Autonomy 共用同一个 set
        self.stale: tuple[set, set] | None = None     # 设置改了还没跟上：(要重新加载的扩展, 该开着的模块)
        goals.TEMPLATES.clear()
        rules.reset()

    # ---------------- 发现与加载 ----------------
    def available(self) -> dict[str, Manifest]:
        local, self.bad = scan(self.local_dir, is_bundled=False)
        for name in set(local) & set(bundled()):
            del local[name]
            self.bad[name] = f"{name}：和自带的扩展重名，换一个目录名"
        return {**bundled(), **local}

    def on(self, name: str) -> bool:
        """PA_MODULES 里的名字：整个扩展，或者某个扩展里能单独关的一部分。"""
        return name in self.gw.cfg.modules

    def wanted(self, m: Manifest) -> bool:
        return m.always or self.on(m.name) if m.is_bundled else m.name in self._trust()

    def load_all(self):
        """该开着、还没加载的都加载上。"""
        found = [m for m in self.available().values() if self.wanted(m) and m.name not in self.loaded]
        for bundled_first in (True, False):          # 自带的先全部就位：重名时该让步的是本地扩展
            self._load_in_order([m for m in found if m.is_bundled == bundled_first])

    def _load_in_order(self, todo: list[Manifest]):
        while todo:       # 被依赖的先加载；一轮下来一个都加载不了，剩下的就是缺依赖或互相依赖
            ready = [m for m in todo if all(r in self.loaded for r in m.requires)]
            for m in ready or todo:
                try:
                    if not m.is_bundled and self._trust()[m.name] != fingerprint(m.path):
                        raise ExtensionError(f"文件改过了，要你重新确认：/ext enable {m.name}")
                    self.load(m)
                except ExtensionError as e:
                    self.problems[m.name] = str(e)
                    log.warning("扩展 %s 没有加载：%s", m.name, e)
            todo = [m for m in todo if m not in ready] if ready else []

    def load(self, m: Manifest):
        """要么完整加载，要么什么都不留下。"""
        missing = [r for r in m.requires if r not in self.loaded]
        if missing:
            raise ExtensionError(f"要先开启它依赖的扩展：{'、'.join(missing)}")
        api = ExtensionAPI(self.gw, m, self.opts.setdefault(m.name, {}))
        try:
            _import(m).register(api)
            tools = [*api.tools, *(a.tool() for a in api.actions if a.nl)]
            self._check(api)
        except Exception as e:
            _forget(m)
            if not isinstance(e, ExtensionError):
                log.exception("扩展 %s 的 register 出错", m.name)
                e = ExtensionError(f"代码出错：{type(e).__name__}: {e}")
            raise e
        # 有自己处理函数的命令不给用法提示：Action 都不认识时要落到处理函数，而不是停在提示上
        self.gw.actions.extend(api.actions, {**{c: d for c, d in m.commands.items() if c not in api.commands}, **api.usage})
        self.gw.tools.update({t.name: t for t in tools})
        self.gw.memory.tool_space.update(api.spaces)
        self.gw.memory.not_memory |= api.not_memory
        for job, _ in api.jobs:
            self.gw.add_builtin(job)
        self.auto |= api.auto
        self.loaded[m.name] = api
        self.problems.pop(m.name, None)
        self._goals_changed(api, on=True)
        self._occasions_changed(api, on=True)
        for ch in api.channels:
            self.gw.plug(ch)

    def _goals_changed(self, api: ExtensionAPI, *, on: bool):
        """goal_propose 的说明和参数由登记了的几种目标拼成：多一种、少一种都要重新拼。"""
        if api.goals:
            for name, t in api.goals.items():
                goals.TEMPLATES.pop(name, None)
                if on:
                    goals.TEMPLATES[name] = t
            self.gw.refresh_goal_tool()

    def _occasions_changed(self, api: ExtensionAPI, *, on: bool):
        if api.occasions:
            for key, o in api.occasions.items():
                rules.OCCASIONS.pop(key, None)
                if on:
                    rules.OCCASIONS[key] = o
            self.gw.refresh_rule_tool()

    def _check(self, api: ExtensionAPI):
        names = [x.name for x in (*api.tools, *api.actions)]
        taken = {n for n in names if n in self.gw.tools or self.gw.actions.get(n) or names.count(n) > 1}
        others = list(self.loaded.values())
        used = {*api.commands, *(a.command for a in api.actions if a.command)} - api.aliases
        taken |= {c for c in api.manifest.commands if c in self.gw.base_commands() or any(c in x.manifest.commands for x in others)}
        taken |= {k for k in (*api.cards, *api.requests, *api.goals) if any(k in x.cards or k in x.requests or k in x.goals for x in others)}
        taken |= {j.id for j, _ in api.jobs if j.id in self.gw.scheduler.jobs} | {ch.name for ch in api.channels if ch.name in self.gw.channels}
        taken |= {o.label for k, o in api.occasions.items() if k in rules.OCCASIONS or o.label in {x.label for x in rules.OCCASIONS.values()}}
        if taken:
            raise ExtensionError(f"名字已经被占用：{'、'.join(sorted(taken))}")
        extra = used - set(api.manifest.commands)
        if api.manifest.is_bundled:      # 自带扩展可以给底座的命令加子命令（学习目标的 /目标 deadline）
            extra -= self.gw.base_commands()
        if extra:
            raise ExtensionError(f"命令没写进清单的 [commands]：{'、'.join(sorted(extra))}")

    def unload(self, name: str):
        users = [n for n, x in self.loaded.items() if name in x.manifest.requires]
        if users:
            raise ExtensionError(f"还有扩展在用它：{'、'.join(users)}")
        api = self.loaded.pop(name)
        gone = {t.name for t in api.tools} | {a.name for a in api.actions}
        self.gw.actions.remove(gone)
        for n in gone:
            self.gw.tools.pop(n, None)
            self.gw.memory.tool_space.pop(n, None)
        for c in api.manifest.commands:
            self.gw.actions.usage.pop(c, None)
        self.gw.memory.not_memory -= api.not_memory
        self._goals_changed(api, on=False)
        self._occasions_changed(api, on=False)
        for job, _ in api.jobs:
            self.gw.scheduler.jobs.pop(job.id, None)
        self.auto -= gone
        for ch in api.channels:
            self.gw.unplug(ch)
        for task in api.asides:
            task.cancel()
        _forget(api.manifest)

    async def halt(self):
        """网关要关了：后台的长活停在能接着做的地方。"""
        tasks = [t for x in self.loaded.values() for t in x.asides]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=10)

    def follow(self, changed=(), modules: set[str] | None = None):
        """跟上设置：modules 是现在该开着的模块（没变就不传），changed 是自己的设置改过、要重新加载的扩展。
        有任务在跑就先记着，网关在一轮结束时再调 settle：换扩展会改变这一轮能用的工具。"""
        names, mods = self.stale or (set(), self.gw.cfg.modules)
        self.stale = (names | set(changed), mods if modules is None else modules)
        self.settle()

    def settle(self):
        if self.stale is None or self.gw.busy():
            return
        (names, mods), self.stale = self.stale, None
        names |= mods ^ self.gw.cfg.modules
        self.gw.cfg.modules = mods
        stop = []
        for name, api in self.loaded.items():         # 按加载顺序走，被依赖的在前：它要重来，用它的也得跟着重来
            if names & {name, *api.manifest.switches} or set(stop) & set(api.manifest.requires):
                stop.append(name)
        for name in reversed(stop):
            self.unload(name)
        self.problems.clear()
        self.load_all()
        self.gw.catalog_changed()

    # ---------------- 底座向扩展要东西 ----------------
    def _each(self, event: str, own=(), skip=None):
        """own：底座自己的几份 [(order, fn)]，和扩展的一起排。顺序号相同的按登记先后。"""
        rows = [(order, "底座", fn) for order, fn in own]
        rows += [(order, name, fn) for name, api in self.loaded.items() if name != skip for order, fn in api.handlers[event]]
        return sorted(rows, key=lambda r: r[0])

    @contextmanager
    def _guard(self, name: str, event: str):
        """一个扩展出错只少它那一份，不影响别的扩展和底座。"""
        try:
            yield
        except Exception:
            log.exception("%s 处理 %s 出错", name, event)

    def collect(self, event: str, *args, own=(), skip: str | None = None) -> list:
        """挨个问一遍，空的不要。skip：不问这个扩展（它自己在问别人）。"""
        out = []
        for _, name, fn in self._each(event, own, skip):
            with self._guard(name, event):
                if got := fn(*args):
                    out.append(got)
        return out

    async def gather(self, event: str, *args, own=()) -> list:
        """collect 的 async 版：一个一个来，后面的看得到前面写进库里的东西。"""
        out = []
        for _, name, fn in self._each(event, own):
            with self._guard(name, event):
                if got := await done(fn(*args)):
                    out.append(got)
        return out

    def guard(self, tool, args) -> str | None:
        """before_tool 钩子。检查本身出错时不放行：白名单没查成，不等于查过了。"""
        for _, name, fn in self._each("guard"):
            try:
                reason = fn(tool, args)
            except Exception:
                log.exception("%s 检查工具 %s 时出错", name, tool.name)
                reason = f"「{name}」的检查出错了，{tool.name} 先不执行。"
            if reason:
                return reason
        return None

    def flat(self, event: str, *args, own=()) -> list:
        return [x for got in self.collect(event, *args, own=own) for x in got]

    def page(self, name: str) -> dict:
        return {k: v for got in self.collect("page", name) for k, v in got.items()}

    def job(self, id_: str):
        return next((fn for x in self.loaded.values() for j, fn in x.jobs if j.id == id_), None)

    def _find(self, table: str, key: str):
        return next((getattr(x, table)[key] for x in self.loaded.values() if key in getattr(x, table)), None)

    def request(self, kind: str):
        return self._find("requests", kind)

    def slow(self, kind: str) -> bool:
        return any(kind in x.slow for x in self.loaded.values())

    def command(self, cmd: str):
        return self._find("commands", cmd)

    def card(self, kind: str):
        return self._find("cards", kind)

    def toast(self, kind: str, action: str) -> str | None:
        return (self._find("toasts", kind) or {}).get(action)

    def may_suggest(self, command: str) -> bool:
        """建议卡片上的按钮只能跑提了建议的那个扩展自己的命令。"""
        cmd = command.split(" ", 1)[0]
        return any(cmd in x.manifest.commands for x in self.loaded.values() if x.handlers["suggest"])

    def goal_run(self, template: str):
        return self._find("goal_runs", template)

    def _switched_off(self) -> dict[str, str]:
        """{命令: 名字}：扩展开着，但管这个命令的那部分单独关掉了。"""
        return {c: s.title for x in self.loaded.values() for k, s in x.manifest.switches.items()
                if not self.on(k) for c in s.commands}

    def catalog(self) -> list[tuple[str, str]]:
        off = self._switched_off()
        return [(c, d) for x in self.loaded.values() for c, d in x.manifest.commands.items() if c not in off]

    def as_said(self, text: str) -> str | None:
        """这条命令其实是要跟主 agent 说一句话：返回那句话。"""
        cmd, _, arg = text.partition(" ")
        for name, x in self.loaded.items():
            if cmd in x.says:
                with self._guard(name, cmd):
                    return x.says[cmd](arg.strip())
        return None

    def with_pages(self) -> list[str]:
        """开着的扩展里，哪些有桌面端页面（desktop/index.js）。只算自带的：本地扩展不能带桌面端脚本（D83 ⑧）。"""
        return [n for n, x in self.loaded.items() if x.manifest.is_bundled and (x.manifest.path / "desktop" / "index.js").is_file()]

    async def first(self, event: str, *args):
        """只要一份的事件：第一个说得上来的算数。"""
        return next(iter(await self.gather(event, *args)), None)

    def off_hint(self, cmd: str) -> str | None:
        """命令属于某个没开的扩展：告诉用户怎么开，而不是说没有这个命令。"""
        if title := self._switched_off().get(cmd):
            return f"{title}模块没有开启。可以在设置里打开。"
        for m in self.available().values():
            if cmd in m.commands and m.name not in self.loaded:
                why = self.problems.get(m.name)
                return f"「{m.title}」扩展没有开启" + (f"（{why}）" if why else "") + f"。打开：/ext enable {m.name}"
        return None

    def channels(self) -> list:
        return [ch for x in self.loaded.values() for ch in x.channels]

    def setup_questions(self) -> list[dict]:
        return [q for x in self.loaded.values() for q in x.setup.values()]

    # ---------------- /ext：只能由用户用 ----------------
    def _trust(self) -> dict:
        return self.gw.memory.store.kv_get(TRUST_KV) or {}

    def _set_trust(self, name: str, mark: str | None):
        trust = self._trust()
        trust.pop(name, None)
        self.gw.memory.store.kv_set(TRUST_KV, {**trust, name: mark} if mark else trust)

    def run_command(self, arg: str) -> str:
        w = arg.split()
        if not w:
            return self.describe()
        if w[0] not in ("enable", "disable") or not 2 <= len(w) <= 3:
            return "用法：/ext 看全部 · /ext enable <名字> · /ext disable <名字>"
        m = self.available().get(w[1])
        if m is None:
            return self.bad.get(w[1]) or f"没有叫 {w[1]} 的扩展。/ext 看全部；自己写的放在 {self.local_dir}"
        if self.gw.busy():
            return "有任务在运行，先等它结束或 /stop：开关扩展会改变这一轮能用的工具。"
        try:
            return self._enable(m, w[2] if len(w) > 2 else "") if w[0] == "enable" else self._disable(m)
        except ExtensionError as e:
            return f"「{m.title}」没有{'开启' if w[0] == 'enable' else '关闭'}：{e}"
        finally:
            self.gw.catalog_changed()

    def _enable(self, m: Manifest, code: str) -> str:
        if m.name in self.loaded:
            return f"「{m.title}」已经开着了。"
        if m.is_bundled:
            self.load(m)
            return f"已开启「{m.title}」。{self._summary(m.name)}{self._save_modules(m.name, on=True)}"
        mark = fingerprint(m.path)
        if code != mark[:8]:
            n = len(code_files(m.path))
            return (("确认码对不上，文件可能刚改过。\n" if code else "")
                    + f"「{m.title}」是本地扩展：{m.path}（{n} 个文件）\n{m.description or '（清单里没有写说明）'}\n"
                    + (f"命令：{'、'.join(m.commands)}\n" if m.commands else "")
                    + "它的代码会在网关里运行，和你同权限，能读到你的记忆和密钥，审批拦不住。只启用你看过、信得过的代码。\n"
                    f"确认启用：/ext enable {m.name} {mark[:8]}")
        self.load(m)
        self._set_trust(m.name, mark)
        return f"已启用「{m.title}」。{self._summary(m.name)}文件改动后会自动停用，要重新确认。"

    def _disable(self, m: Manifest) -> str:
        if m.always:
            raise ExtensionError("它是核心功能，一直开着。" + (
                f"只能单独关掉：{'、'.join(s.title for s in m.switches.values())}（设置页的“功能”里）。" if m.switches else ""))
        trusted = not m.is_bundled and m.name in self._trust()
        if m.name not in self.loaded and not trusted:
            return f"「{m.title}」本来就没开。"
        if m.name in self.loaded:
            self.unload(m.name)
        if m.is_bundled:
            return f"已关闭「{m.title}」，数据都还在。{self._save_modules(m.name, on=False)}"
        self._set_trust(m.name, None)
        self.problems.pop(m.name, None)
        return f"已关闭「{m.title}」，数据都还在。"

    def _save_modules(self, name: str, *, on: bool) -> str:
        self.gw.cfg.modules = self.gw.cfg.modules | {name} if on else self.gw.cfg.modules - {name}
        res = self.gw.settings.update({"PA_MODULES": dump(self.gw.cfg.modules)})
        return "\nPA_MODULES 在环境变量里另有设置，重启后以那边为准。" if res["overridden"] else ""

    def _summary(self, name: str) -> str:
        api = self.loaded[name]
        tools = [self.gw.tools[n] for n in (*(t.name for t in api.tools), *(a.name for a in api.actions if a.nl))]
        ask = [t.name for t in tools if not t.read_only and t.name not in api.auto]
        free = [t.name for t in tools if t.name not in ask]
        said = "直接执行的工具" if api.manifest.is_bundled else "它标成只读、会直接执行的工具"     # 是不是真只读代码查不出来
        return (f"命令：{'、'.join(api.manifest.commands)}。" if api.manifest.commands else "") + (
            f"{said}：{'、'.join(free)}。" if free else "") + (f"每次要你确认的工具：{'、'.join(ask)}。" if ask else "")

    def describe(self) -> str:
        lines, seen = ["扩展："], self.available()
        for m in seen.values():
            state = "开着" if m.name in self.loaded else "没开"
            why = "" if m.name in self.loaded else self.problems.get(m.name, "")
            lines.append(f"- {m.name}「{m.title}」{state}" + ("" if m.is_bundled else "（本地）")
                         + (f"：{why}" if why else f"：{m.description}" if m.description else ""))
        lines += [f"- {why}" for why in self.bad.values()]
        return "\n".join(lines) + f"\n开关：/ext enable|disable <名字>。自己写的扩展放在 {self.local_dir}"

    async def tell_stopped(self):
        """启用过的本地扩展这次没加载（多半是文件改过）：主动说一声，同一个原因只说一次。"""
        kv = self.gw.memory.store
        for m in self.available().values():
            if m.is_bundled or m.name in self.loaded or m.name not in self._trust():
                continue
            why = self.problems.get(m.name, "")
            key, mark = f"ext_told:{m.name}", _mark_or_none(m.path) or why
            if kv.kv_get(key) != mark:
                sent, _ = await self.gw.delivery.user(f"本地扩展「{m.title}」这次没有加载：{why}", "extension")
                if sent:
                    kv.kv_set(key, mark)


async def done(res):
    """处理函数可以是普通函数，也可以是 async：等出最后的结果。"""
    return await res if inspect.isawaitable(res) else res


def _mark_or_none(path: Path) -> str | None:
    try:
        return fingerprint(path)
    except (ExtensionError, OSError):
        return None


def _module(m: Manifest) -> str:
    return f"{BUNDLED_PACKAGE}.{m.name}" if m.is_bundled else f"orbit_ext_{m.name}"


def _import(m: Manifest):
    if m.is_bundled:
        return importlib.import_module(_module(m))
    _forget(m)
    spec = importlib.util.spec_from_file_location(_module(m), m.path / "__init__.py", submodule_search_locations=[str(m.path)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_module(m)] = mod           # 扩展里的 from . import x 要能找到自己
    spec.loader.exec_module(mod)
    return mod


def _forget(m: Manifest):
    """本地扩展关掉后改了代码再开，要读到新的。自带的随网关一起更新，不用管。"""
    if not m.is_bundled:
        for n in [n for n in sys.modules if n == _module(m) or n.startswith(_module(m) + ".")]:
            del sys.modules[n]
