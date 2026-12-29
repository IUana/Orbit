"""Gateway：常驻进程的中枢。对应 OpenClaw 的 Gateway，但只有一个用户、一个进程。

    渠道（本机 / 手机 / 调度器）──Inbound──▶ inbox ──▶ handle()
                                                    ├─ /命令        → command()
                                                    ├─ 主会话正忙   → active[-1].steer(text)   （steering）
                                                    └─ 否则         → 必要时重置会话 → 新建 run 任务

- 主会话：各渠道共用一个（OpenClaw 的 main session），一天一段（D90）：凌晨换新的，旧会话交给后台整理成 episodes，
  最后几句由 talks.py 带进新会话的第一轮。凌晨没开机，就在当天第一句话或早报之前换。
- 一次只跑一个主 run；定时任务可以和它并发，因为它们不写主会话。
- 这个文件只管组装、收消息和跑主会话。底座自己的命令在 commands.py，页面请求在 pages.py，卡片按钮在 card_actions.py，
  定时任务和早晚报在 jobs.py，主动发出去的话在 delivery.py；具体功能都是扩展，经 ext.py 登记进来（D83）。
"""
import asyncio
import contextvars
import dataclasses
import inspect
import json
import logging
import sqlite3
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from ..agent import Agent
from ..session import INTERRUPTED, NOT_STARTED, Session
from ..tools import ToolError
from .approval import Approvals
from .autonomy import PERMISSION_KV, PERMISSION_MODES, STANDARD, Autonomy
from .card_actions import CARDS
from .channels import Inbound
from .clock import describe_sched_zone, fmt_time
from .commands import COMMANDS, brief_actions
from .daily.planner import plan_candidates
from .delivery import Delivery
from .jobs import Jobs
from .mailbox import Mailbox
from .memory_fix import MemoryFix
from .profile import advance_profile_init, has_active_profile_init
from .prompts import build_personal_prompt
from .ptools import make_note_tools
from .recovery import Recovery
from .selfdoc import make_self_docs_tool
from .steps import Steps
from .talks import Talks
from .pages import PAGES, SLOW
from . import cards, names
from . import suggest as suggest_mod
from .config_actions import make_config_actions
from .config_actions import shown_value as _shown
from .settings import BY_KEY, LIVE, NotConfigured, Settings, setup_hint
from .actions import ActionRegistry
from .reminders import ReminderBook
from .scheduler import Job, Scheduler, first_run
from .ext import ExtensionHost, Turn, done
from . import goals as goals_mod
from . import focus, focus_actions, follow, places, rule_actions, rule_watch, rules
from .telemetry import Tracer, attach_usage_recorder
from .unfinished import Unfinished

log = logging.getLogger("myagent.gateway")

# 当前这一轮对话 / 这条命令里等着发的确认卡片：[(渠道, 卡片, 文字版, 在表 card_queue 里的编号)]，回复发出后再发，见 Gateway._emit_card。
# 用 ContextVar 而不是实例字段：对话跑着的时候用户还能敲斜杠命令，两边的卡片不能混
_CARDS = contextvars.ContextVar("pending_cards", default=None)
_ASKED = contextvars.ContextVar("asked", default=None)      # 正在执行的命令是从哪个渠道敲的：卡片发回那里，不是上一轮对话的渠道
STOP = Inbound("system", "\x00stop")
CHATTING = timedelta(minutes=30)      # 停下这么久才算这会儿没在聊，可以换会话


class Gateway:
    def __init__(self, cfg, llm, memory, clock, channels: dict, *, extra_tools=(), online=False,
                 quarantine_llm=None, ext_opts=None, setup_missing=()):
        self.cfg, self.llm, self.memory, self.clock = cfg, llm, memory, clock
        self.online = online                  # 能不能去外部取数据。只有 cli 传 True：测试和评测忘了注入假数据源时也不会联网
        # D70：启动时缺的必填模型配置。非空 = 只开渠道和设置接口，不跑定时任务，对话一律回“先完成向导”
        self.setup_missing = list(setup_missing)
        if cfg.blocked_keywords:
            self.memory.store.set_blocked_keywords(cfg.blocked_keywords)
        self.quarantine_llm = quarantine_llm or memory.llm
        self.channels = channels              # 只有连上了的；扩展的渠道等 run_forever 开始才启动（plug）
        self.opened = False
        self.inbox: asyncio.Queue[Inbound] = asyncio.Queue()
        self.mail = Mailbox(memory.store, clock)      # 用户的话先存下来再处理，被强行结束也不丢（D97）
        self.approvals = Approvals(cfg.approval_timeout, memory.store, clock)
        self.ext = ExtensionHost(self, ext_opts)      # D83：功能以扩展的形式接入，底座不认识任何具体扩展
        self.autonomy = self.load_autonomy()
        self.settings = Settings(cfg.home)        # D70：设置页 / 首启向导经本机渠道读写配置
        self.pending_undo: list[dict] = []       # D71 ⑨：这一轮直接执行的设置改动，回复后发“撤销”卡片
        self.memory.by_side = True               # 召回分学习 / 生活两边，主次每句话由代码判断（D79）
        self.memory.ext = self.ext               # 召回、抽取、归档时顺带问扩展（D83）
        self.follow = follow.Follow(self)                    # 改了主意，连带着查一遍（D100）
        self.memory.watchers = [rule_watch.Watch(memory.store, self.clock), self.follow]      # 抽取时顺便认“没说以后的纠正”（D89）和改了主意
        self.talks = Talks(memory, cfg.home / "sessions", clock)            # 换会话时带几句、翻旧对话（D90）
        self.memory_fix = MemoryFix(self.talks, lambda: memory.embedder, self._show_card)      # 照原话改正一条记忆（D101）
        self.delivery = Delivery(self)            # 主动发出去的话
        self.jobs = Jobs(self)                    # 早晚报和别的定时任务
        self.scheduler = Scheduler(cfg.home / "cron.json", clock, self.jobs.on_due, is_busy=self.busy)
        self.main: Agent | None = None
        self.main_task: asyncio.Task | None = None
        self.stopped: list[Agent] = []       # 用户中断的那一轮里的 agent：停下来之后从这里取没人回答的消息
        self.active: list[Agent] = []        # 正在运行的 agent 栈；steering 发给最里层
        self.origin: str | None = None        # 当前主 run 来自哪个渠道
        self.pending_notes: list[tuple[str, dict]] = []   # 主 run 进行中发出的主动消息，run 结束后补进主会话，见 note()
        self.followups: list[Inbound] = []    # 这一轮结束后再处理的消息：用户选了“排到下一轮”，或到达时 agent 已停、任务还没收尾
        self.stopped_queue: list[Inbound] = []    # 用户中断时还排着队的消息：停下来之后和插话一起退回输入框
        self.turn: Turn | None = None         # 主会话正在跑（或刚跑完）的一轮
        self._after_interrupt = False         # 这一轮是用户打断上一个任务后开始的（D82）
        self.kickoff: str | None = None      # 命令回复之后要接着跑的一轮（from_user=False），比如 /复盘 的访谈说明
        self.background: set[asyncio.Task] = set()
        self.tracer = Tracer(cfg.home / "logs" / "traces.jsonl", clock, events_path=cfg.home / "logs" / "events.jsonl")
        self.approvals.span = self.tracer.span
        if getattr(self.memory, "tracer", None) is None:
            self.memory.tracer = self.tracer
        self._attach_usage()
        self.steps = Steps(memory.store, clock)   # 每一步写操作做没做完（D97）
        self.unfinished = Unfinished(self)        # 做到一半被强行结束的那一轮
        self.recovery = Recovery(self)            # 重启之后把没办完的接上；过后才批准的写操作也归它
        self.reminders = ReminderBook(self.scheduler, self.memory.store)
        self.reminders.sync()
        self.actions = self._build_actions()
        self.tools = self._build_tools(extra_tools)
        self.jobs.register()
        self.ext.load_all()
        self.refresh_goal_tool()

    # ---------------- 组装 ----------------
    def _attach_usage(self):
        """每个模型对象挂一个 caller 标签（D45）。共用同一个对象时按 bg → quarantine → main 的顺序只挂一次。"""
        store = self.memory.store
        attach_usage_recorder(self.memory.llm, store, "bg")
        if self.quarantine_llm is not self.memory.llm:
            attach_usage_recorder(self.quarantine_llm, store, "quarantine")
        if self.llm is not self.memory.llm and self.llm is not self.quarantine_llm:
            attach_usage_recorder(self.llm, store, "main")

    def load_autonomy(self) -> Autonomy:
        auto = Autonomy.load(self.cfg.home / "autonomy.toml")
        auto.mode_getter = lambda: self.memory.store.kv_get(PERMISSION_KV) or STANDARD
        auto.ext_auto = self.ext.auto
        return auto

    def policy(self, mode: str):
        """每次决策都取当前的 self.autonomy：/autonomy reload 之后已经建好的 agent 也立即生效。"""
        def decide(tool, args, agent):
            return self.autonomy.policy(mode)(tool, args, agent)
        return decide

    def last_said(self) -> str:
        """主会话里用户最近一句原话（raw）：工具核对“用户到底说了什么”用，召回块和工具输出不算。"""
        turns = self.main_agent().session.user_turns()
        return turns[-1]["text"] if turns else ""

    def _build_actions(self) -> ActionRegistry:
        """命令即工具（D57）：这些操作的斜杠命令和模型工具来自同一份定义。"""
        reg = ActionRegistry()
        store = self.memory.store
        for actions, usage in (
            goals_mod.make_goal_actions(store, self.clock, show_card=self._show_card,
                                        user_turns=lambda: [t["text"] for t in self.main_agent().session.user_turns()],
                                        permission=lambda: self.autonomy.permission(),
                                        judged=lambda conclusion: self.ext.first("judged", conclusion)),
            rule_actions.make_rule_actions(store, self.clock, show_card=self._show_card, session=lambda: self.main_agent().session, llm=self.memory.llm),
            focus_actions.make_focus_actions(store, self.clock, show_card=self._show_card, session=lambda: self.main_agent().session, llm=self.memory.llm,
                                             changed=self.follow.focus_changed, running=self.running_titles, more=lambda: follow.listing(store)),
            (self.follow.actions(), {}),
            ([self.memory_fix.action()], {}),
            brief_actions(self),
            ([self.unfinished.action()], {}),
            make_config_actions(self.settings, self.apply_settings, self._config_changed),
        ):
            reg.extend(actions, usage)
        return reg

    def _build_tools(self, extra):
        tools = (
            self.memory.tools()
            + [make_self_docs_tool(), self.talks.tool()]
            + self.actions.tools()
            + list(extra)
        )
        if self.cfg.notes_roots:
            tools += make_note_tools(self.cfg.notes_roots, self.cfg.notes_write_dir, places.FileBook(self.memory.store, self.clock))
        return {t.name: t for t in tools}

    def refresh_goal_tool(self):
        """goal_propose 的说明和参数跟着登记了的目标种类走；一种都没有就不给模型看。"""
        a = self.actions.get("goal_propose")
        if goals_mod.TEMPLATES:
            a.description, a.schema = goals_mod.propose_spec()
            self.tools[a.name] = a.tool()
        else:
            self.tools.pop(a.name, None)

    def refresh_rule_tool(self):
        """rule_add 的说明里列着能选的场合，跟着扩展变。"""
        a = self.actions.get("rule_add")
        a.description, a.schema = rule_actions.spec()
        self.tools[a.name] = a.tool()

    def add_builtin(self, job: Job):
        """内置任务（底座自己的和扩展登记的）：不进 cron.json，每次启动重新排，at 按调度时区。"""
        job.next_run = first_run(job, self.clock.now(), self.scheduler.tz)
        self.scheduler.jobs[job.id] = job

    def busy(self) -> bool:
        return bool(self.main_task and not self.main_task.done())

    def asked_from(self) -> str | None:
        """正在执行的这条命令是从哪个渠道敲的。"""
        return _ASKED.get() or self.origin

    def approval_channel(self):
        # 编码子 agent 运行期间审批改走手机（D55 ③）：它的 shell 读得到本机接口的 token
        if self.coder_running() and (remote := self.remote_channel()):
            return remote
        return self.channels.get(self.origin) or self.push_channel()

    def remote_channel(self):
        """手机那边的渠道：人不在电脑前也收得到。没有就是 None。"""
        return next((ch for ch in self.channels.values() if getattr(ch, "remote", False)), None)

    def push_channel(self):
        """主动发的话往哪发。"""
        return self.remote_channel() or next(iter(self.channels.values()), None)

    def plug(self, ch):
        """扩展登记的渠道。网关已经跑起来了就当场连，不用重启。"""
        if self.opened:
            self.spawn(self._start_channel(ch), name=f"start:{ch.name}")

    def unplug(self, ch):
        if self.channels.get(ch.name) is ch:
            del self.channels[ch.name]
        if self.opened:
            self.spawn(ch.stop(), name=f"stop:{ch.name}")

    async def _start_channel(self, ch):
        """扩展的渠道连不上只少它一个，网关照常。"""
        try:
            await ch.start(self)
        except Exception:
            log.exception("渠道 %s 没有启动", ch.name)
            return
        if ch in self.ext.channels():      # 连的这会儿扩展可能又关掉了
            self.channels[ch.name] = ch
            self.recovery.wake.set()

    def coder_running(self) -> bool:
        """有没有直接在这台电脑上跑命令的子 agent。沙箱里的不算：它读不到本机接口的 token（D98）。"""
        return any(getattr(a, "name", "") == "coder" and not getattr(a, "sealed", False) for a in self.active)

    async def run_coder(self, coder: Agent, prompt: str, *, sealed: bool = False, aside: bool = False) -> str:
        """跑一个有 shell 的子 agent：按 coder 档审批，进度转给这一轮的渠道；它排在 active 最后，
        用户的新消息因此转给它，/stop 也会一路取消到它。sealed：它的工具都在沙箱里，里面的操作不逐条问。
        aside：在后台跑，和对话互不相干：进度不发到对话里，/stop 停不到它。被取消就当成程序要关了，留着以后接着跑；
        用户真的叫停的，叫停的那边先把 coder.leaving 设成 False。"""
        coder.name, coder.sealed, coder.aside, coder.leaving = "coder", sealed, aside, aside
        coder.on("before_tool", self.approvals.hook(coder, self.policy("sandbox" if sealed else "coder"), self.approval_channel, task_grants=True))
        coder.on("event", self.tracer.agent_event_hook() if aside else self.forward_event)
        coder.on("event", self._logged)
        coder.perform = partial(self.steps.run, coder)
        if self.steps.fill(coder):               # 接着做重启前的：断在的那一步要么没轮到，要么可能只做了一半
            coder.session.close_calls(INTERRUPTED if self.steps.half(coder.session, coder.tools) else NOT_STARTED)
        if aside:
            keep = False
            try:
                return await coder.run(prompt, from_user=False)
            except asyncio.CancelledError:
                keep = coder.leaving
                raise
            finally:
                if not keep:
                    self.steps.clear_aside(coder.session.path.name)
        self.active.append(coder)
        try:
            return await coder.run(prompt, from_user=False)
        finally:
            self.active.remove(coder)

    def shutdown(self):
        """orbit stop：让 run_forever 退出（收尾：取消 run、等后台记忆任务、关渠道）。"""
        self.inbox.put_nowait(STOP)

    def command_catalog(self) -> list[dict]:
        """/help 和客户端补全用；没开的模块的命令不列（D71 ⑦：“+”菜单只列能用的）。"""
        return [{"cmd": c, "desc": d} for c, d in [*((c, d) for c, (d, _) in COMMANDS.items() if d), *self.ext.catalog()]]

    def catalog(self) -> dict:
        """客户端跟着扩展变的东西：能用的命令、开着的扩展里哪些有桌面端页面、内部名字的中文叫法。连上时发，开关扩展之后再发。"""
        return {"commands": self.command_catalog(), "extensions": self.ext.with_pages(), "names": names.table()}

    def catalog_changed(self):
        if send := getattr(self.channels.get("local"), "catalog", None):
            self.spawn(send(self.catalog()), name="catalog")

    @staticmethod
    def base_commands() -> set[str]:
        return set(COMMANDS)

    def apply_settings(self, changed) -> list[str]:
        """把能立即生效的设置同步到运行中的状态，返回已生效的键。早晚报时间顺带重排内置任务，扩展的开关和设置交给 ext.follow。
        被环境变量覆盖的键不动：实际生效的仍是环境变量里的值。"""
        applied, exts, mods = [], set(), None
        jobs = {"PA_MORNING_BRIEF_AT": "morning-brief", "PA_EVENING_CHECKIN_AT": "evening-checkin"}
        switches = {"PA_MORNING_BRIEF": "morning-brief", "PA_EVENING_CHECKIN": "evening-checkin"}
        for key in changed:
            attr, f = LIVE.get(key), BY_KEY[key]
            if key in self.settings.external:
                continue
            if f.kind == "modules":
                mods = self.settings.enabled()
            elif f.module:            # 扩展的设置项：扩展用的时候现取；有的在 register 里就用了，所以还要重新加载
                self.cfg.ext[key] = self.settings.environ.get(key) or ""
                exts.add(f.group)
                applied.append(key)
            if attr is None:
                continue
            value = self.settings.environ.get(key) or BY_KEY[key].default or None
            setattr(self.cfg, attr, value)
            job = self.scheduler.jobs.get(jobs.get(key, ""))
            if job is not None and value:
                job.at = value
                job.next_run = first_run(job, self.clock.now(), self.scheduler.tz)
            job = self.scheduler.jobs.get(switches.get(key, ""))
            if job is not None:
                job.enabled = value != "off"
                if job.enabled:
                    job.next_run = first_run(job, self.clock.now(), self.scheduler.tz)
            applied.append(key)
        if exts or mods is not None:
            self.ext.follow(exts, mods)
        return applied

    def running_titles(self) -> list[str]:
        """还在跑的东西的名字，整理重点清单时给模型参考。"""
        return [f"定时任务：{name}" for _, name in self.jobs.lasting()] + [f"目标：{g['goal']}" for g in goals_mod.live_goals(self.memory.store)]

    def _config_changed(self, key: str, old: str, new: str):
        self.pending_undo.append({"key": key, "old": old, "new": new})

    async def _send_undo_cards(self, channel: str):
        """D71 ⑨：直接执行的设置改动，回复后跟一张“撤销”卡片。出错只记日志。"""
        undo, self.pending_undo = self.pending_undo, []
        ch = self.channels.get(channel)
        if not undo or ch is None or not hasattr(ch, "send_card"):
            return
        for u in undo:
            label = BY_KEY[u["key"]].label
            text = f"已改{label}：{_shown(u['key'], u['old'])} → {_shown(u['key'], u['new'])}"
            card = cards.card("设置已更改", text, cards.button("撤销", kind="config_undo", action="undo", **u))
            try:
                await ch.send_card(card, text)
            except Exception:
                log.exception("发送撤销卡片失败")

    def page(self, kind: str):
        """这个页面请求由谁处理；没人认识就是 None。"""
        fn = PAGES.get(kind)
        return partial(fn, self) if fn else self.ext.request(kind)

    def slow(self, kind: str) -> bool:
        return kind in SLOW or self.ext.slow(kind)

    async def request(self, msg: dict) -> dict:
        """本机渠道上页面的请求：底座自己的在 pages.py，其余是扩展登记的（D83）。参数不对回 error，文本给用户看；
        回复带上请求里的 req，前端用它对应请求和回复。"""
        kind = msg.get("type")
        try:
            handler = self.page(kind)
            if handler is None:
                raise ValueError(f"这个页面用不了：对应的扩展没有开启（{kind}）。")
            out = {"type": kind, **await done(handler(msg))}
        except (ValueError, TypeError, ToolError) as e:
            out = {"type": "error", "text": str(e)}
        return out if msg.get("req") is None else {**out, "req": msg["req"]}

    async def _send_refs(self, channel: str, agent, turn: int):
        """D74 ⑦：回复发出去之后告诉桌面端这一轮参考了几条记忆（只有本机渠道接这个）。"""
        ch = self.channels.get(channel)
        if not hasattr(ch, "send_refs"):
            return
        from .memory_view import refs_by_turn
        try:
            n = refs_by_turn(self.memory.store, agent.session.path.name).get(turn)
            if n:
                await ch.send_refs(agent.session.path.name, turn, n)
        except Exception:       # 只是个展示，失败不影响对话
            log.exception("发送记忆引用数失败")

    def status_snapshot(self) -> dict:
        """给客户端状态栏用：召回开关、手机入口在不在线、下一个固定任务。"""
        jobs = [j for j in self.scheduler.jobs.values() if j.enabled and j.next_run and not j.quiet]
        nxt = min(jobs, key=lambda j: j.next_run) if jobs else None
        when = None
        if nxt:
            dt = datetime.fromtimestamp(nxt.next_run, self.clock.now().tzinfo)
            when = dt.strftime("%H:%M") if dt.date() == self.clock.now().date() else dt.strftime("%m-%d %H:%M")
        return {"recall": bool(self.memory.recall_enabled),
                "remote": getattr(self.remote_channel(), "name", None), "busy": self.busy(),
                "busy_origin": self.origin if self.busy() else None,
                "permission": self.autonomy.permission(), "permission_label": PERMISSION_MODES[self.autonomy.permission()],
                "tz": getattr(self.scheduler.tz, "key", None),   # 桌面端按用户时区显示时间（D50：本机时区不是用户时区）
                "next_job": {"name": nxt.name, "at": when} if nxt else None}

    def forward_event(self, type_, data):
        """把 agent 事件转给发起这个 run 的渠道（只有 CLI 会渲染流式输出）。"""
        if type_ == "interim_reply":
            ch = self.channels[self.origin]   # pa 把 interim 和最终回复分开渲染：reply 表示这一轮结束
            self.spawn((ch.interim if hasattr(ch, "interim") else ch.reply)(data["text"]), name="interim_reply")
            return
        ch = self.channels.get(self.origin)
        if ch is not None and hasattr(ch, "on_event"):
            ch.on_event(type_, data)

    def spawn(self, coro, name: str = "bg", *, fresh: bool = False):
        """fresh：不带现在这一轮的上下文（排队的卡片、正在做的那一步、轨迹）。比这一轮活得久的都要这样，不然它的卡片会排进一个再也不发的队里。"""
        task = asyncio.create_task(coro, name=name, context=contextvars.Context() if fresh else None)
        self.background.add(task)

        def _on_done(t: asyncio.Task):
            self.background.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                log.error("后台任务 %s 异常: %r", name, exc, exc_info=(type(exc), exc, exc.__traceback__))
                self.tracer.record_span(
                    "error", f"bg:{name}", status="error", error=f"{type(exc).__name__}: {exc}"
                )

        task.add_done_callback(_on_done)
        return task

    # ---------------- 主会话 ----------------
    def _new_session_path(self) -> Path:
        at = self.clock.now()
        while (path := self.cfg.home / "sessions" / f"main-{at:%Y%m%d-%H%M%S}.jsonl").exists():      # 同一秒里换了两次：别接着写旧的那份
            at += timedelta(seconds=1)
        return path

    def _current_session(self) -> Session:
        pointer = self.cfg.home / "sessions" / "CURRENT"
        if pointer.is_file():
            path = self.cfg.home / "sessions" / pointer.read_text(encoding="utf-8").strip()
        else:
            path = self._new_session_path()
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(path.name, encoding="utf-8")
        return Session(path, clock=self.clock.time)

    def main_agent(self) -> Agent:
        if self.main is None:
            agent = Agent(self.llm, self.tools, self._current_session(), self.system_prompt(), name="main")
            agent.on("before_run", self.memory.recall)
            agent.on("before_run", self._last_talk)
            agent.on("before_run", self._turn_context)
            agent.on("before_run", self._interrupt_note)
            agent.on("run_end", self.memory.after_run)
            agent.on("before_tool", self.ext.guard)
            agent.on("before_tool", self.approvals.hook(agent, self.policy("main"), self.approval_channel, keep=True))
            agent.on("event", self.forward_event)
            agent.on("event", self._logged)
            agent.on("event", self.tracer.agent_event_hook())
            agent.perform = partial(self.steps.run, agent)
            self.main = agent
        return self.main

    def system_prompt(self, proactive=False) -> str:
        return build_personal_prompt(self.cfg.home, self.memory.core_prompt(), today=self.clock.now().date(), proactive=proactive, ext=self.ext,
                                     user_rules=rules.prompt_block(self.memory.store, ("reply", "brief") if proactive else None))

    def needs_reset(self, session: Session, *, ahead: timedelta = timedelta(0)) -> bool:
        """这段会话是不是前一天开始的（D90）。以前空闲 4 小时也换：早报 7:30 发，用户中午才说话，早报就被切掉了。
        看第一句的时间而不是最后一句：早报、提醒也算一句，看最后一句的话，早报一发就永远不用换了。
        正聊着不换，停下半小时再说。ahead：夜间整理在换日之前跑，提前按换日之后算。"""
        span = session.span()
        if span is None:
            return False
        now = self.clock.now()
        first, last = (datetime.fromtimestamp(t, now.tzinfo) for t in span)   # 和 now 同一时区，换日按用户时区算
        if now - last < CHATTING:
            return False
        boundary = (now + ahead).replace(hour=self.cfg.daily_reset_hour, minute=0, second=0, microsecond=0)
        if boundary > now + ahead:
            boundary -= timedelta(days=1)
        return first < boundary

    def rotate(self, reason="manual"):
        """换新会话；旧会话在后台整理进长期记忆（facts 补完、episodes）。
        用户自己敲 /new 是想重新开始：不记接的是哪一段，新会话就不会带上之前的话。"""
        old = self.main_agent().session
        path = self._new_session_path()
        if reason != "manual" and path != old.path:
            Session(path, clock=self.clock.time).append("opened", after=old.path.name)
        (self.cfg.home / "sessions" / "CURRENT").write_text(path.name, encoding="utf-8")
        self.main = None
        if old.transcript():
            self.memory.archive_later(old)
        log.info("session rotated (%s): %s -> %s", reason, old.path.name, path.name)

    def redo_archives(self):
        """没整理成的旧会话再试一次（多半是当时断网）。开机和每小时的例行检查里调。"""
        for name in self.memory.owed_archives():
            path = self.cfg.home / "sessions" / name
            if path.is_file():
                self.memory.archive_later(Session(path, clock=self.clock.time))
            else:
                self.memory.archive_done(name)

    def _logged(self, type_, data):
        """用户的话已经写进会话日志：收件箱里那份可以清掉了（D97）。"""
        if type_ in ("agent_start", "steered"):
            self.mail.done(data["meta"].get("inbox", 0))

    async def _run_main(self, text: str, channel: str, *, from_user: bool = True, item: Inbound | None = None, calls=(),
                        since: int | None = None, tries: int = 0, approved: int = 0):
        """from_user=False：系统替用户发起的一轮（比如 /复盘 的访谈说明），不记 raw，不会被当成用户原话。
        calls：先由代码做掉的几步（用户过后才批准的那一步）；approved 是它的编号。
        since：接着跑日志里从这里开始、重启前没跑完的那一轮；tries：接着做第几次了（unfinished.pick_up）。"""
        # trace 预览会落进 PA_HOME/logs/traces.jsonl：原话里有密钥 / 证件号就脱敏（不变量 10，12-12 防呆测试）
        preview = self.memory.store.redact_sensitive(text[:120])
        with self.tracer.span("run", "main", attrs={"channel": channel, "input": preview}) as sp:
            agent = self.main_agent()
            via = None if channel.startswith("local") else channel
            relay = getattr(self.channels.get("local"), "relay", None) if via else None
            if relay and from_user and since is None:
                await relay("user", text, via)      # D71 ⑤：桌面端实时显示手机上的对话（TUI 只显示一行提示）
            replay_from = len(agent.session.events)          # 含这一轮的 system prompt 变化，回放时一起看
            sp.set_attr("session", self.rel_home(agent.session.path))
            agent.set_system_prompt(self.system_prompt())   # core memory 和 active skill 列表改动从这一轮生效
            self.origin = channel
            self.active = [agent]
            start_idx = len(agent.session.events) if since is None else since
            turn = self.turn = Turn(text, from_user, agent.session, start_idx)
            _CARDS.set([(self.channels[channel], json.loads(c["card"]), c["fallback"], c["id"]) for c in self.recovery.take_cards()]
                       if tries else [])      # 这一轮跑在自己的 Task 里，不用复位
            self.stopped = []
            self.unfinished.started(start_idx, channel, tries=tries, approved=approved)       # 被强行结束的话，重启时靠它知道停在哪
            try:
                self.pending_undo.clear()
                meta = {**({"via": via} if via else {}), **({"inbox": item.id} if item and item.id else {})}
                turn.reply = await agent.run(text, from_user=from_user, meta=meta, calls=calls, since=since)
                reply = "\n\n".join([turn.reply, *self.ext.collect("footer", turn)])
                await self.channels[channel].reply(reply)
                self.unfinished.finished(resumed=tries > 0)
                await self._send_refs(channel, agent, start_idx)
                if relay:
                    await relay("assistant", reply, via)
                await self._flush_cards()
                await self._send_undo_cards(channel)
                if from_user:
                    await self._maybe_suggest(channel, text, agent.session.events[start_idx:])
            except asyncio.CancelledError:
                turn.error = "cancelled"
                sp.set_status("cancelled")
                if not agent.leaving:
                    await self.channels[channel].reply("[已停止]")
                    await self._return_unanswered(channel)
            except Exception as e:  # 模型或网络出错：告诉用户，进程不退出
                turn.error = f"{type(e).__name__}: {e}"
                sp.set_status("error", turn.error)
                log.exception("main run failed")
                more = self.unfinished.failed() if tries and self.unfinished.running else ""
                try:
                    from .onboarding import brief_error
                    did = "你批准的那一步已经执行了，接着往下说的时候出的错。" if approved and self.approvals.get(approved)["state"] == "doing" else ""
                    await self.channels[channel].reply(f"[出错了] {did}{brief_error(e, timeout=None)}{more}")
                except Exception:   # 渠道自己也挂了（比如断网发不出去）：至少别让异常从 run 里漏出去
                    log.exception("发送错误提示也失败了（渠道 %s）", channel)
            finally:
                if not (agent.leaving and turn.error == "cancelled"):      # 网关要关了：什么都不收，重启后从断的地方接着做
                    if approved:
                        self.approvals.settle(approved, stopped=turn.error == "cancelled")
                    elif item:                      # 召回时就出了错的，话没写进日志：用户已经看到报错，重启后不再自己处理一遍
                        self.mail.done(item.id)
                    if self.unfinished.running:
                        self.unfinished.finished(resumed=tries > 0)
                    await self._flush_cards()       # 中断或出错时，已经生成的预览照样给用户看
                    self.ext.collect("turn_end", turn, own=[(0, lambda t: rule_watch.after_turn(self.memory.store, self.clock, t)), (1, lambda t: self.follow.wake())])
                self.active = []
                sp.set_attr("events", [replay_from, len(agent.session.events)])
                self._flush_notes()

    def stop_run(self, *, keep_queue: bool = False) -> bool:
        """用户中断正在跑的一轮（Esc / 停止按钮 / /stop）。发起的渠道有输入框时，先让 agent 把没回答的插话留着，
        停下来之后退回输入框；没有输入框的（手机）照旧写进会话日志。
        排着队的消息也一起退回：用户说停，就不该紧接着又跑起下一条。keep_queue=True（选了“打断当前任务”）时队列照常往下走。"""
        if not self.busy():
            return False
        if hasattr(self.channels.get(self.origin), "return_input"):
            if not keep_queue:
                mine = lambda i: i.channel == self.origin and not (i.approved or i.resume)      # 不是用户说的话，退不回输入框，照样轮到它
                self.stopped_queue = [i for i in self.followups if mine(i)]
                self.followups = [i for i in self.followups if not mine(i)]
            self.stopped = list(self.active)     # 停止过程中 coder 会从 active 里摘掉，先记下来
            for a in self.stopped:
                a.hold_inbox = True
        self.main_task.cancel()
        return True

    async def _return_unanswered(self, channel: str):
        agents, self.stopped = self.stopped, []
        queued, self.stopped_queue = self.stopped_queue, []
        said = [t for a in agents for t in a.take_unanswered()]
        texts = [*said, *(i.text for i in queued)]
        for n in [getattr(t, "meta", {}).get("inbox", 0) for t in said] + [i.id for i in queued]:
            self.mail.done(n)                # 回到输入框里了，不归收件箱管了
        if queued:
            self._notify_queue(channel)
        if texts:
            await self.channels[channel].return_input(texts)

    def _notify_queue(self, channel: str):
        """排队的消息变了：告诉发起的客户端（TUI 把排队中的几条列在对话区底部）。"""
        ch = self.channels.get(channel)
        if hasattr(ch, "queue_changed"):
            ch.queue_changed([i.text for i in self.followups if i.channel == channel])

    def _hold(self, item: Inbound, *, first: bool = False):
        """这条消息等当前这一轮结束再处理。再次轮到它时如果又有任务在跑，也只排队、不插话。"""
        self.followups.insert(0 if first else len(self.followups), item)
        self._notify_queue(item.channel)

    def _last_talk(self, _text: str) -> str:
        """before_run 钩子：新会话的第一轮，带上前一段的最后几句。读不了只是接不上话，不能影响这一轮。"""
        try:
            return self.talks.carry(self.main_agent().session)
        except Exception:
            log.exception("带上一段对话失败")
            return ""

    async def _turn_context(self, _text: str) -> str:
        """before_run 钩子：上次没守住的规则，和扩展要带进这一轮的话。"""
        own = [(0, lambda t: rule_watch.nudge(self.memory.store, self.clock, t.text) if t.from_user else ""),
               (0, lambda t: focus.reminder(self.memory.store, self.clock) if t.from_user else "")]
        return "".join(f"\n{x}" for x in await self.ext.gather("turn_start", self.turn, own=own))

    def _interrupt_note(self, _text: str) -> str:
        """before_run 钩子：上一个任务是被这句话打断的。不说明的话，日志里是两条连着的用户消息，模型会把被打断的也接着做完。"""
        after, self._after_interrupt = self._after_interrupt, False
        return "\n<interrupted>用户打断了上一个任务来说下面这句话。先处理这句；没做完的部分不要自己接着做，除非用户要求。</interrupted>" if after else ""

    async def _maybe_suggest(self, channel: str, text: str, new_events):
        """顺带建议（D70 ⑧）：时机由代码判断，跟在回复后面发一张带按钮的卡片。出错只记日志，不影响对话。"""
        if getattr(self.cfg, "suggestions", "on") == "off":
            return
        try:
            ch = self.channels.get(channel)
            if ch is None or not hasattr(ch, "send_card"):
                return
            if not self.ext.collect("occupied") and (ask := rule_watch.question(self.memory.store, self.clock)):
                return await ch.send_card(*ask)          # 同一件事说过两次：问要不要记成规则，比介绍功能先
            s = suggest_mod.pick(self.ext, self.memory.store, self.clock, text=text, new_events=new_events, lead=self.memory.last_lead)
            if s is None:
                return
            await ch.send_card(suggest_mod.card(s, channel), s["text"])
            suggest_mod.mark_shown(self.memory.store, self.clock, s["key"])
        except Exception:
            log.exception("顺带建议失败")

    def rel_home(self, path: Path) -> str:
        try:
            return Path(path).relative_to(self.cfg.home).as_posix()
        except ValueError:
            return str(path)

    def _flush_notes(self):
        if self.pending_notes and not self.busy() and not self.unfinished.due():      # 重启前断着的那一轮要原地接着跑，日志里先别插话
            if self.needs_reset(self.main_agent().session):       # 夜里没开机，早报先到：写进新的一段，不然中午一换会话它就没了
                self.rotate("daily")
            session = self.main_agent().session
            for text, marks in self.pending_notes:       # 标上 tainted 的，整理 episode 时只留占位，不会混进长期记忆
                session.add_message({"role": "assistant", "content": text}, **marks)
            self.pending_notes.clear()

    def note(self, label: str, text: str, *, not_memory: bool = False, aside: bool = False):
        """主动发给用户的话补进主会话，接着聊的时候模型知道自己说过；正在跑的一轮结束了再写。aside：只给模型看，历史里不显示。"""
        marks = {k: True for k, on in (("tainted", not_memory), ("aside", aside)) if on}
        self.pending_notes.append((f"[{label} · {fmt_time(self.clock.now())}] {text}", marks))
        self._flush_notes()

    # ---------------- 入口 ----------------
    def submit(self, item: Inbound) -> bool:
        """先存进数据库再排队（D97）。返回 False：渠道重复投递的，已经收过了。"""
        try:
            if not self.mail.put(item):
                return False
        except sqlite3.Error:            # 磁盘满了之类：存不下也别让用户的话石沉大海，照常处理
            log.exception("收到的消息没能存下来，直接处理")
        self.inbox.put_nowait(item)
        return True

    async def run_forever(self):
        # 启动日志里明写调度时区：以后怀疑“提醒时间不对”时先看这一行
        log.info(describe_sched_zone(self.scheduler.tz))
        loop = asyncio.get_running_loop()
        prev_handler = loop.get_exception_handler()

        def _loop_exception_handler(_loop, context):
            exc = context.get("exception")
            msg = context.get("message", "unhandled loop exception")
            log.error("事件循环未捕获异常: %s (%r)", msg, exc,
                      exc_info=(type(exc), exc, exc.__traceback__) if exc else None)
            self.tracer.record_span(
                "error", "event_loop", status="error",
                error=f"{msg}: {type(exc).__name__}: {exc}" if exc else msg,
            )

        loop.set_exception_handler(_loop_exception_handler)
        if not self.setup_missing:
            # 首次见面的开场白（D72）要在渠道开张之前写进主会话：桌面端一连上就拉历史，正好看到它
            from . import onboarding as ob
            ob.greet_once(self.memory.store, self.clock, self.main_agent().session)
            self.recovery.start()
        for ch in self.channels.values():
            await ch.start(self)
        self.opened = True
        for ch in self.ext.channels():
            self.plug(ch)
        # 开机补发放到后台：补一份早报要抓 arXiv / RSS / 邮件再逐条过隔离分读器，要好几分钟。
        # 以前在这里同步 await，收件箱整段时间不处理，pa 连上之后发什么都卡住（2026-12-08）
        if self.setup_missing:      # 没有模型：补发早报、心跳这些都跑不了，等向导配好、重启之后再说
            log.warning("模型未配置（缺 %s），网关以设置模式启动", ", ".join(self.setup_missing))
            ticker = asyncio.create_task(asyncio.Event().wait())
        else:
            self.spawn(self.recovery.run(), name="recovery")
            self.spawn(self.jobs.startup(), name="startup-catch-up")
            ticker = asyncio.create_task(self.scheduler.run_forever())
        beat = asyncio.create_task(self.unfinished.beat())
        try:
            while True:
                item = await self.inbox.get()
                if item is STOP:   # 只认内部的停止信号：任何渠道发 /exit 都不能把常驻网关关掉
                    break
                try:   # 一条消息出错只影响它自己：常驻网关不能因为一条命令退出（别的渠道和定时任务会跟着停）
                    await self.handle(item)
                except Exception:
                    log.exception("处理消息失败（渠道 %s）：%s", item.channel, item.text[:80])
        finally:
            ticker.cancel()
            beat.cancel()
            self.approvals.closing = True        # orbit stop、设置页里重启：等着点的审批、还没写进日志的话都留到下次
            if self.busy():
                for a in self.active:            # 做到一半的也留着：不当成用户不想做了
                    a.leaving = True
                self.main_task.cancel()
                await asyncio.wait([self.main_task], timeout=10)
            await self.ext.halt()
            await self.memory.drain()
            for ch in list(self.channels.values()):
                try:
                    await ch.stop()
                except Exception:
                    log.exception("关闭渠道 %s 失败", getattr(ch, "name", "?"))
            # 剩下的后台任务在这里停，不留给 asyncio.run：它把所有任务一起取消，正好有命令刚要启动时会一直等下去，网关退不掉
            if rest := [t for t in self.background if not t.done()]:
                for t in rest:
                    t.cancel()
                await asyncio.wait(rest, timeout=10)
            loop.set_exception_handler(prev_handler)

    async def handle(self, item: Inbound):
        if item.approved or item.resume:
            if self.busy():
                self._hold(item)
            elif item.resume:
                if more := self.unfinished.pick_up():
                    self._start_main(channel=item.channel, item=item, **more)
            elif self.approvals.get(item.approved)["state"] == "approved":
                self._start_main("", item.channel, from_user=False, item=item)
            return
        text = item.text.strip()
        text = self.ext.as_said(text) or text        # item 留着原话：排队后退回输入框的应该是用户敲的那一句
        if item.again and (text.startswith("/") or not self.busy()):
            await self.recovery.remind(item)
        if text.startswith("/"):
            # 先执行命令，再找回复对象：pa 的连接可能在排队期间断开了（2026-12-08：这里抛 KeyError 把网关整个带崩，
            # 那笔 /记账 也没记上）。命令照常执行，回复对象不在就只记日志
            token, asked = _CARDS.set([]), _ASKED.set(item.channel)
            self.mail.doing(item.id)
            try:
                await self._handle_command(text, item)
            finally:
                for q in _CARDS.get():       # 敲命令的窗口已经关了，没地方发
                    self.card_sent(q[3])
                _CARDS.reset(token)
                _ASKED.reset(asked)
                self.mail.done(item.id)
            return
        if self.setup_missing:
            self.mail.done(item.id)
            await self.channels[item.channel].reply(setup_hint(self.setup_missing))
            return
        if not self.busy() and has_active_profile_init(self.memory.store):
            res = advance_profile_init(self.memory.store, self.clock, text)
            self.mail.done(item.id)
            await self.channels[item.channel].reply(res["message"])
            return
        if self.busy():
            running = bool(self.active and self.active[-1].running)
            if item.if_busy == "steer" and running:
                self.active[-1].steer(text, **({"inbox": item.id} if item.id else {}))   # 正在干活：插进下一个 step（有 sub-agent 时发给 sub-agent）
            elif item.if_busy == "interrupt" and running and self.origin == item.channel:   # 只能打断自己发起的
                self._hold(dataclasses.replace(item, if_busy="queue", interrupted=True), first=True)
                self.stop_run(keep_queue=True)
            else:                             # 用户选了排队；或者 agent 已经停了、回复还在发送：等这个 run 结束后当新消息处理
                self._hold(item)
            return
        self._start_main(text, item.channel, item=item)

    async def _handle_command(self, text: str, item: Inbound):
        asked = self.channels.get(item.channel)
        try:
            result = await self.command(text, channel=item.channel)
        except NotConfigured as e:     # 设置模式下要用模型的命令（/brief、/dream……）
            result = str(e)
        except Exception as e:         # 以前只记日志，用户那边没有任何回应；扩展的命令出错也走这里（D83）
            log.exception("命令执行出错：%s", self.memory.store.redact_sensitive(text[:80]))
            result = f"这条命令执行出错了（{type(e).__name__}），详情在网关日志里。"
        ch = self.channels.get(item.channel) or (asked if getattr(asked, "remote", False) else None)      # 在手机上关掉了手机入口：这句还回得去
        if ch is None:
            log.warning("命令 %s 已执行，但发起的渠道 %s 已断开，结果没有送达：%s",
                        self.memory.store.redact_sensitive(text[:40]), item.channel,
                        str(result)[:120].replace("\n", " "))
            return
        await ch.reply(result)
        await self._flush_cards()
        kickoff, self.kickoff = self.kickoff, None
        if kickoff is not None and not self.busy():   # /复盘 这类命令：回完提示后由 agent 接着往下聊
            self._start_main(kickoff, item.channel, from_user=False)

    def _start_main(self, text: str, channel: str, *, from_user: bool = True, item: Inbound | None = None, **more):
        """more：接着做重启前那一轮时才有，见 _run_main 和 unfinished.pick_up。"""
        if not more and self.needs_reset(self.main_agent().session):
            self.rotate("daily")
        self._after_interrupt = bool(item and item.interrupted)
        if item and item.approved:
            text, more["calls"] = self.recovery.step(item.approved)
            more["approved"] = item.approved
        if item and item.ref and hasattr(self.channels.get(channel), "turn_started"):
            self.channels[channel].turn_started(item.ref)
        self.main_task = asyncio.create_task(self._run_main(text, channel, from_user=from_user, item=item, **more))
        self.main_task.add_done_callback(self._requeue_followups)

    def _requeue_followups(self, _task):
        items, self.followups = self.followups, []
        for item in items:
            self.inbox.put_nowait(item)
        for channel in {i.channel for i in items}:
            self._notify_queue(channel)
        self.ext.settle()          # 这一轮里改过扩展的开关或设置：现在换，赶在下一条消息之前

    async def _emit_card(self, ch, card: dict, text_fallback: str, *, keep: bool = True):
        """确认卡片一律跟在回复后面（12-22 issue：以前工具一执行就发，卡片总是抢在 agent 说话之前弹出来）。
        主会话的一轮、一条斜杠命令各有自己的队列（_CARDS），回复发出去之后由 _flush_cards 发；
        不在这两种场景里（早报、定时任务），或者对方收到回复就断开（orbit cmd / ask），就立即发。
        排队的存进数据库，和生成它的那一步一起提交：没发出去就断了的，重启后补发（D97）。keep=False：别处会再摆出来，不用存。"""
        queue = _CARDS.get()
        if queue is None or getattr(ch, "cards_before_reply", False):
            await ch.send_card(card, text_fallback=text_fallback)
        else:
            n = 0
            if keep:
                with self.memory.store.db as db:
                    n = db.execute("INSERT INTO card_queue(channel, card, fallback, at) VALUES (?, ?, ?, ?)",
                                   (ch.name, json.dumps(card, ensure_ascii=False), text_fallback, self.clock.time())).lastrowid
            queue.append((ch, card, text_fallback, n))

    def card_sent(self, n: int):
        if n:
            with self.memory.store.db as db:
                db.execute("DELETE FROM card_queue WHERE id = ?", (n,))

    def _drop_cards(self, preview_ids: set[str]):
        """同一轮里又出了一份同主题的预览：还在排队的旧卡片不再发（D77 ⑩）。"""
        queue = _CARDS.get() or []
        for q in [q for q in queue if any((b.get("value") or {}).get("preview_id") in preview_ids
                                          for e in q[1].get("elements", []) for b in e.get("actions", []))]:
            queue.remove(q)
            self.card_sent(q[3])

    async def _flush_cards(self):
        """发排队的卡片。发不出去就退回纯文本（正文里有 confirm / discard 命令），不能让预览悄悄消失。"""
        queue = _CARDS.get()
        while queue:
            ch, card, text, n = queue.pop(0)
            try:
                await ch.send_card(card, text_fallback=text)
            except Exception as e:
                log.warning("卡片发送失败，改发文字：%r", e)
                try:
                    await ch.reply(text)
                except Exception:
                    log.exception("卡片的文字版也没发出去")
            self.card_sent(n)

    async def _show_card(self, card: dict, text_fallback: str, *, channel: str | None = None) -> bool:
        """预览卡：发给发起这一轮（或这条命令）的渠道；渠道不支持或发送失败返回 False，由调用方改发文字。"""
        ch = self.channels.get(channel or _ASKED.get() or self.origin)
        if ch is None or not hasattr(ch, "send_card"):
            return False
        try:
            await self._emit_card(ch, card, text_fallback)
        except Exception as e:
            log.warning("预览卡发送失败：%r", e)
            return False
        return True

    def check_free(self, then: str, *, skip: str | None = None):
        """引导式活动（画像引导、测验、复盘访谈）同一时间只能有一个：两边都在等用户回答，说的话不知道该算给谁。"""
        own = [{"what": "进行 /profile 冷启动引导", "cancel": "/profile cancel"}] if skip != "profile" and has_active_profile_init(self.memory.store) else []
        for x in own + self.ext.collect("occupied", skip=skip):
            raise ToolError(f"当前正在{x['what']}，请先完成或发送 `{x['cancel']}` 取消后再{then}。")

    def on_card_action(self, value: dict, channel: str | None = None):
        """用户点了卡片上的按钮：底座自己的在 card_actions.py，其余是扩展登记的。返回结果，或者 None（草稿不在了）。
        channel：从哪个渠道点的，写进 value，接着还要发卡片的就发回那里。
        处理函数是 async 的（要读写很多文件），返回的是能 await 的：渠道等它做完再说结果；渠道先断了，它照样做完。"""
        kind = value.get("kind")
        value = {"channel": channel, **value}
        with self.tracer.span("card", str(kind or "unknown"), attrs={"action": value.get("action")}):
            fn = CARDS.get(kind)
            handler = partial(fn, self) if fn else self.ext.card(kind)
            res = handler(value) if handler else None
        return asyncio.shield(self.spawn(res, name=f"card:{kind}")) if inspect.isawaitable(res) else res

    async def command(self, text: str, *, channel: str | None = None) -> str:
        """一条斜杠命令归谁：没开的扩展 → 命令即工具（D57，和模型工具走同一个函数）→ 扩展的处理函数 → 底座自己的（commands.py）。"""
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        if hint := self.ext.off_hint(cmd):
            return hint
        out = await self.actions.dispatch(cmd, arg)
        if out is not None:
            return out
        if handler := self.ext.command(cmd):
            return await done(handler(arg, channel))
        if cmd in COMMANDS:
            return await done(COMMANDS[cmd][1](self, arg))
        return "可用命令：\n" + "\n".join(f"- {c['cmd']}  {c['desc']}" for c in self.command_catalog())

    def plan_candidates(self) -> list[dict]:
        return plan_candidates(self.ext, self.memory.store, self.clock)
