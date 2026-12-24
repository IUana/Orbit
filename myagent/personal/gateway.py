"""Gateway：常驻进程的中枢。对应 OpenClaw 的 Gateway，但只有一个用户、一个进程。

    渠道（CLI / 飞书 / 调度器）──Inbound──▶ inbox ──▶ handle()
                                                    ├─ /命令        → command()
                                                    ├─ 主会话正忙   → active[-1].steer(text)   （steering）
                                                    └─ 否则         → 必要时重置会话 → 新建 run 任务

- 主会话：CLI 和飞书共用一个（OpenClaw 的 main session）。空闲超过 idle_reset_hours，或跨过 daily_reset_hour，
  下一条消息到来时先换新会话，旧会话交给后台整理成 episodes。触发重置的那条消息在新会话里继续。
- 定时任务和 heartbeat 在各自的隔离会话里跑（cron/<job>.jsonl），只给只读工具；有话要说才发，
  并把发出去的内容补进主会话，用户回复时主 agent 知道自己刚才说了什么。
- 一次只跑一个主 run；cron 任务可以和它并发，因为它们不写主会话。
"""
import asyncio
import contextvars
import dataclasses
import inspect
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

from ..agent import Agent
from ..compaction import estimate_tokens
from ..session import Session
from ..tools import ToolError, params
from .approval import Approvals
from .autonomy import PERMISSION_KV, PERMISSION_MODES, STANDARD, Autonomy, parse_permission
from .channels import Inbound
from .clock import describe_sched_zone, fmt_time, in_window
from .memory.dream import (
    apply_dream_proposal,
    discard_dream_proposal,
    format_dream_proposal,
    get_pending_dream,
)
from .profile import (
    advance_profile_init,
    cancel_profile_init,
    commit_profile_init,
    format_profile,
    has_active_profile_init,
    import_profile_seed,
    profile_add,
    profile_clear,
    profile_edit,
    profile_remove,
    start_profile_init,
)
from .prompts import build_personal_prompt
from .ptools import make_arxiv_tool, make_note_tools
from .selfdoc import make_self_docs_tool
from .modules import command_module, disabled_hint, tool_module
from .pairing import MAX_TRIES, Pairing
from . import suggest as suggest_mod
from .config_actions import make_config_actions
from .config_actions import shown_value as _shown
from .settings import BY_KEY, LIVE, NotConfigured, Settings, SettingsError, setup_hint
from .actions import Action, ActionRegistry, empty, sub
from .reminders import ReminderBook, blocks_deadline, is_promotional, make_reminder_actions
from .scheduler import Job, Scheduler, first_run
from .skills import (
    approve_skill,
    disable_skill,
    draft_skill_from_playbook,
    finish_skill_run,
    list_active_skills,
    make_skill_guard,
    make_skill_load_tool,
    propose_skill_from_playbook,
)
from .life import trips as trips_mod
from .life.travel import TravelPlanner, extract_prefs, tier_from_text
from .life.travel_sources import TravelSources
from .mcp_client import load_specs
from .life.ledger import make_ledger_actions
from .memory.scope import LABEL as SPACE_LABEL
from .memory.scope import normalize
from .subagent import make_delegate_tool
from .tasks import make_task_actions
from . import goals as goals_mod
from . import learning as learning_mod
from . import research as research_mod
from . import judgment_evidence, judgment_review
from . import judgment_record as record_mod
from . import judgments as judgments_mod
from .memory import decisions as decisions_mod
from .telemetry import Tracer, attach_usage_recorder, render_replay
from .vault.graphcolor import update_obsidian_graph_colors
from .vault.index import scan_vault
from .vault.moc import rebuild_mocs
from .vault import paths as paths_mod
from .vault import quiz as quiz_mod
from .vault.playbooks import (
    MAX_ITEMS as PLAYBOOK_MAX_ITEMS,
    MAX_QUOTE as PLAYBOOK_MAX_QUOTE,
    SECTIONS as PLAYBOOK_SECTIONS,
    begin_review_interview,
    build_playbook_preview,
    cancel_review_interview,
    check_verbatim,
    commit_playbook_preview,
    has_active_interview,
    list_promotable_playbooks,
)
from .vault.spots import (
    commit_spot_preview,
    discard_preview,
    dismiss_concept,
    format_graph_inventory,
    propose_spot,
    prune_dirty_concepts,
)

log = logging.getLogger("myagent.gateway")

# 当前这一轮对话 / 这条命令里等着发的确认卡片：[(渠道, 卡片, 文字版)]，回复发出后再发，见 Gateway._emit_card。
# 用 ContextVar 而不是实例字段：对话跑着的时候用户还能敲斜杠命令，两边的卡片不能混
_CARDS = contextvars.ContextVar("pending_cards", default=None)
STOP = Inbound("system", "\x00stop")

# 斜杠命令目录：/help 文本和 pa 的补全列表（握手时下发，D55）都来自这里，新增命令只改一处
COMMANDS = [
    ("/new", "开始新会话，旧会话后台整理进长期记忆"),
    ("/stop", "停止正在运行的任务"),
    ("/memory", "记忆：search 词 | off | on | disable id | enable id | deny id | edit id 文本 | space id 学习|生活|通用 | export | forget id"),
    ("/profile", "用户画像：查看、编号编辑、init 冷启动、import"),
    ("/dream", "画像归并提案：生成、查看、确认"),
    ("/brief", "立即生成一份早报（不发送）；/brief show [YYYY-MM-DD] 看已发的"),
    ("/checkin", "立即生成晚间打卡（不发送）"),
    ("/feedback", "早报条目反馈：/feedback <item_id> <动作>"),
    ("/papers", "顶会论文池：/papers 看状态 · /papers refresh 后台刷新"),
    ("/记账", "记账：/记账 35 午饭 · undo [#id] · 汇总 · 列表 · 预算 · 规则"),
    ("/trip", "行程规划：/trip 12-20 从北京去上海 3 天 预算 3000 · revise · confirm · show · done"),
    ("/task", "任务账本：/task · done | close | keep | snooze"),
    ("/沉淀", "把概念沉淀成 Spot（预览后确认）"),
    ("/复盘", "复盘访谈（agent 提问，可以随时追问或跳过），生成 Playbook 预览：/复盘 [主题] | cancel | confirm <id>"),
    ("/测验", "测验（agent 一题一题问，可要提示、可跳过）：/测验 [主题|路径] | cancel"),
    ("/路径", "学习路径：/路径 <目标> 规划（预览后确认）| show [id] | confirm <id> [不设期限] | discard <id>"),
    ("/目标", "目标（科研跟踪 / 学习目标）：/目标 看全部 · pause | resume | close <id> · level <id> <档位> · run <id> · deadline | skip | cap · confirm | discard <草稿 id>"),
    ("/决定", "决策记忆：/决定 看全部 · <结论> 因为 <理由>[；前提：…] · review <id> · retract <id> · confirm | discard <预览 id>"),
    ("/判断", "独立判断：/判断 看全部 · <问题> 要一次判断 · show <id> · object <id> [理由] · delete <id> · mark <预测 id> 对|错|看不出来 · record 成绩 · auto 科研|项目 on|off · confirm | discard <卡片 id>"),
    ("/skill", "Skill：列表 · propose · approve · disable"),
    ("/vault", "Vault 扫描与状态"),
    ("/graph", "概念图谱：概念 | list | prune | rm 概念"),
    ("/reflect", "立即反思一次"),
    ("/context", "看这次请求的上下文占用"),
    ("/inspect", "导出记忆检查页；/inspect metrics [天数] 看指标"),
    ("/trace", "执行轨迹：/trace · <id> · replay <id> · errors（桌面端有可视化的“执行轨迹”页）"),
    ("/autonomy", "自主权档位；/autonomy reload"),
    ("/remind", "提醒与定时任务：即将到来 · 最近投递 · cancel id"),
    ("/cron", "调度器里的全部任务（含内置）"),
]

HEARTBEAT_PROMPT = """现在是例行检查时间。对照 <scratch> 里的清单，结合核心记忆、概念图谱（kg_query）和学习目录，
判断现在有没有值得主动告诉用户的事。"""


class Gateway:
    def __init__(self, cfg, llm, memory, clock, channels: dict, *, extra_tools=(), arxiv=True,
                 quarantine_llm=None, daily_fetcher=None, cal_fetcher=None, travel_llm=None, travel_sources=None,
                 venue_pool_factory=None, goal_arxiv=None, setup_missing=(), judge_llm=None,
                 review_llm=None, judge_arxiv=None):
        self.cfg, self.llm, self.memory, self.clock = cfg, llm, memory, clock
        # D70：启动时缺的必填模型配置。非空 = 只开渠道和设置接口，不跑定时任务，对话一律回“先完成向导”
        self.setup_missing = list(setup_missing)
        if getattr(cfg, "blocked_keywords", None) and hasattr(self.memory.store, "set_blocked_keywords"):
            if not getattr(self.memory.store, "_blocked_keywords", ()):
                self.memory.store.set_blocked_keywords(cfg.blocked_keywords)
        if getattr(self.memory, "vault_root", None) is None and cfg.vault:
            self.memory.vault_root = Path(cfg.vault)
        self.quarantine_llm = quarantine_llm or memory.llm
        self.travel_llm = travel_llm or llm   # 差旅 agent 要调工具，默认用主模型（D58）
        self.judge_llm = judge_llm or llm     # D81：单独判断用的模型（无工具、看不到对话）
        self.review_llm = review_llm          # D81 ⑥：审阅判断用的模型；没配就让判断者的模型单独审，并标明
        self.judge_arxiv = judge_arxiv        # 判断前查 arXiv 的函数（只读、按相关度），只有 cli 注入真实的；不给就不查
        self._turn_judgment: dict | None = None      # 这一轮说到的判断 {"d", "attach"}，回复下面附结论用
        self._turn_from_user = False
        self._judging: set[int] = set()       # 正在重判的判断编号，同一条不并发
        self.daily_fetcher = daily_fetcher
        # D73 ⑥：科研目标每周按检索词查 arXiv，(keywords, since, until) -> raw items。只有 cli 传真实的；测试不联网
        self.goal_arxiv = goal_arxiv
        self._goal_task: asyncio.Task | None = None
        self._cal_texts: tuple[float, list[str]] | None = None     # 画像页的日历缓存（取到的时间, ICS 文本），只在内存里
        self.cal_fetcher = cal_fetcher       # 测试注入：url -> ICS 文本；None 时真的去下载
        # D63 顶会论文池：(store, clock) -> VenuePool。只有 cli 传真实的；不传时不自动建池、每周任务也不联网
        self.venue_pool_factory = venue_pool_factory
        self._venue_refresh: asyncio.Task | None = None
        self.channels = channels
        self.inbox: asyncio.Queue[Inbound] = asyncio.Queue()
        self.approvals = Approvals(cfg.approval_timeout)
        self.autonomy = self._load_autonomy()
        self.settings = Settings(cfg.home)        # D70：设置页 / 首启向导经本机渠道读写配置
        self.pairing = Pairing(clock)            # D70 ④：飞书配对码
        self.pending_undo: list[dict] = []       # D71 ⑨：这一轮直接执行的设置改动，回复后发“撤销”卡片
        self.memory.by_side = True               # 召回分学习 / 生活两边，主次每句话由代码判断（D79）
        self.memory.session_getter = lambda: self.main.session.path.name if self.main else "none"
        self.scheduler = Scheduler(cfg.home / "cron.json", clock, self.on_due, is_busy=self.busy)
        self.main: Agent | None = None
        self.main_task: asyncio.Task | None = None
        self.stopped: list[Agent] = []       # 用户中断的那一轮里的 agent：停下来之后从这里取没人回答的消息
        self.active: list[Agent] = []        # 正在运行的 agent 栈；steering 发给最里层
        self.origin: str | None = None        # 当前主 run 来自哪个渠道
        self.pending_notes: list[str] = []    # 主 run 进行中发出的主动消息，run 结束后补进主会话
        self.followups: list[Inbound] = []    # 这一轮结束后再处理的消息：用户选了“排到下一轮”，或到达时 agent 已停、任务还没收尾
        self.stopped_queue: list[str] = []    # 用户中断时还排着队的消息：停下来之后和插话一起退回输入框
        self._after_interrupt = False         # 这一轮是用户打断上一个任务后开始的（D82）
        self._kickoff: str | None = None      # 命令回复之后要接着跑的一轮（from_user=False），比如 /复盘 的访谈说明
        self.background: set[asyncio.Task] = set()
        self.active_skill_state: dict = {}
        self.tracer = Tracer(cfg.home / "logs" / "traces.jsonl", clock, events_path=cfg.home / "logs" / "events.jsonl")
        self.approvals.span = self.tracer.span
        if getattr(self.memory, "tracer", None) is None:
            self.memory.tracer = self.tracer
        self._attach_usage()
        # 差旅 agent（D58）：数据源默认是 12306 MCP + Open-Meteo + OSM，测试注入离线的假数据源
        self.travel = TravelPlanner(self.travel_llm,
                                    travel_sources or TravelSources.default(cfg.home, load_specs(cfg.home / "mcp.toml")),
                                    cfg.home, clock, on_event=self.forward_event)
        self.reminders = ReminderBook(self.scheduler, self.memory.store)
        self.reminders.sync()
        self.actions = self._build_actions()
        self.tools = self._build_tools(extra_tools, arxiv)
        self._register_builtin_jobs()

    # ---------------- 组装 ----------------
    def _attach_usage(self):
        """每个模型对象挂一个 caller 标签（D45）。共用同一个对象时按 bg → quarantine → main 的顺序只挂一次。"""
        store = self.memory.store
        if not hasattr(store, "record_llm_usage"):
            return
        attach_usage_recorder(self.memory.llm, store, "bg")
        if self.quarantine_llm is not self.memory.llm:
            attach_usage_recorder(self.quarantine_llm, store, "quarantine")
        if self.llm is not self.memory.llm and self.llm is not self.quarantine_llm:
            attach_usage_recorder(self.llm, store, "main")
        if all(self.judge_llm is not x for x in (self.llm, self.memory.llm, self.quarantine_llm)):
            attach_usage_recorder(self.judge_llm, store, "main")
        if self.review_llm is not None and all(self.review_llm is not x for x in (self.llm, self.memory.llm, self.quarantine_llm, self.judge_llm)):
            attach_usage_recorder(self.review_llm, store, "main")
        if all(self.travel_llm is not x for x in (self.llm, self.memory.llm, self.quarantine_llm)):
            # 差旅 agent 是主模型档位（要调工具）；llm_usage.caller 有 CHECK 约束，不为它改表，记在 main 下
            attach_usage_recorder(self.travel_llm, store, "main")

    def _load_autonomy(self) -> Autonomy:
        auto = Autonomy.load(self.cfg.home / "autonomy.toml")
        auto.mode_getter = lambda: self.memory.store.kv_get(PERMISSION_KV) or STANDARD
        return auto

    def set_permission(self, text: str) -> str:
        """全局权限模式（D71 ⑧）：只能由用户切换（桌面端“+”菜单、/autonomy mode），没有对应的模型工具，
        这样被注入的内容也没法把只读模式改回去。"""
        mode = parse_permission(text)
        if mode is None:
            raise ValueError("权限模式只有：标准 / 每步都问 / 只读")
        self.memory.store.kv_set(PERMISSION_KV, mode)
        tail = {"standard": "只读工具和可撤销的写操作自动执行，其他写操作要你确认。",
                "ask": "所有写操作（记账、设提醒、改设置也算）都要你确认。",
                "readonly": "所有写操作一律不执行，只读查询照常。"}[mode]
        return f"权限模式已切换为「{PERMISSION_MODES[mode]}」：{tail}"

    def _policy(self, mode: str):
        """每次决策都取当前的 self.autonomy：/autonomy reload 之后已经建好的 agent 也立即生效。"""
        def decide(tool, args, agent):
            return self.autonomy.policy(mode)(tool, args, agent)
        return decide

    def _last_said(self) -> str:
        """主会话里用户最近一句原话（raw）：工具核对“用户到底说了什么”用，召回块和工具输出不算。"""
        turns = self.main_agent().session.user_turns()
        return turns[-1]["text"] if turns else ""

    def _build_actions(self) -> ActionRegistry:
        """命令即工具（D57）：这些操作的斜杠命令和模型工具来自同一份定义。"""
        reg = ActionRegistry()
        store = self.memory.store
        for actions, usage in (
            make_ledger_actions(store, self.clock, self.cfg.home / "ledger_rules.toml",
                                trip_for=self._trip_for, said=self._last_said),
            make_task_actions(store, self.clock),
            goals_mod.make_goal_actions(store, self.clock, show_card=self._show_card,
                                        user_turns=lambda: [t["text"] for t in self.main_agent().session.user_turns()],
                                        permission=lambda: self.autonomy.permission(), vault=self.cfg.vault,
                                        judged=self._judged_for),
            judgments_mod.make_judgment_actions(
                store, self.clock, self.memory.embedder, show_card=self._show_judgment_card,
                said=lambda: [t["text"] for t in self.main_agent().session.user_turns()],
                start_update=self._start_judgment_update, cite=self._cite_judgment, begin=self._begin_judgment),
            make_reminder_actions(self.reminders),
            trips_mod.make_trip_actions(store, self.cfg.home),
            self._gateway_actions(),
            make_config_actions(self.settings, self.apply_settings, self._config_changed),
        ):
            reg.extend(actions, usage)
        return reg

    def _gateway_actions(self):
        def brief_feedback(item_id: int, action: str) -> str:
            try:
                res = self.on_card_action({"kind": "brief_feedback", "item_id": int(item_id), "action": action})
            except ValueError as e:
                raise ToolError(str(e))
            return f"已记录反馈：{res}"

        def brief_show(date: str = "", kind: str = "morning") -> str:
            date = (date or "").strip() or self.clock.now().strftime("%Y-%m-%d")
            kind = "evening" if kind in ("evening", "晚间", "checkin") else "morning"
            b = self.memory.store.get_brief(date, kind)
            if b is None:
                return f"{date} 没有发过{'晚间打卡' if kind == 'evening' else '早报'}。"
            return b.get("text") or "（这份没有存正文）"

        def papers_status() -> str:
            from .daily.venue_pool import VenuePool
            st = VenuePool(self.memory.store, self.clock).status()
            running = self._venue_refresh is not None and not self._venue_refresh.done()
            lines = [f"顶会论文池：{st['pool']} 篇（未推送 {st['unpushed']}，其中新批次 {st['new']}）"
                     + ("，正在刷新" if running else "") + ("" if st["initialized"] else "，还没建立过")]
            if st["today"]:
                lines.append("今天推送：" + "；".join(f"[{r['venue']} {r['year']}{' · 新' if r['slot'] == 'new' else ''}"
                                                   f"{' · 探索' if r['slot'] == 'explore' else ''}] {r['title']}"
                                                   for r in st["today"]))
            ok = [e for e in st["editions"] if e["status"] == "ok"]
            bad = [e for e in st["editions"] if e["status"] != "ok"]
            if ok:
                lines.append("已收录：" + "、".join(f"{e['venue']} {e['year']}（{e['n_matched']}/{e['n_listed']}）"
                                                for e in ok[:30]))
            if bad:
                lines.append("还没取到：" + "、".join(f"{e['venue']} {e['year']}" for e in bad[:30]))
            return "\n".join(lines)

        def papers_refresh() -> str:
            if self.venue_pool_factory is None:
                raise ToolError("这个进程没有接顶会论文池（只有常驻网关会自动刷新）。")
            if not self.start_venue_refresh():
                return "论文池已经在刷新了，完成后用 /papers 看结果。"
            return "已在后台刷新顶会论文池（只读访问各会议官网，第一次要几分钟到半小时），完成后用 /papers 看结果。"

        def review_start(topic: str = "") -> str:
            return self._review_begin(topic)["guide"]

        async def playbook_preview(title: str = "", trigger=None, criteria=None, steps=None, pitfalls=None) -> str:
            given = {"trigger": trigger, "criteria": criteria, "steps": steps, "pitfalls": pitfalls}
            sections: dict[str, list[str]] = {}
            for key, label in PLAYBOOK_SECTIONS:
                raw = given[key]
                raw = [raw] if isinstance(raw, str) else list(raw or [])
                items = [str(x).strip() for x in raw if str(x).strip()]
                if len(items) > PLAYBOOK_MAX_ITEMS:
                    raise ToolError(f"「{label}」最多 {PLAYBOOK_MAX_ITEMS} 条。")
                if any(len(x) > PLAYBOOK_MAX_QUOTE for x in items):
                    raise ToolError(f"「{label}」里有超过 {PLAYBOOK_MAX_QUOTE} 字的条目，请截取关键的一段。")
                sections[key] = items
            if not sections["trigger"] or not sections["steps"]:
                raise ToolError("至少要有触发场景和操作步骤：还缺的话继续问用户，不要自己补。")
            # D28：正文只能是用户原话。核对范围是当前会话里用户亲口说的话（raw），召回块和工具输出都不算
            said = [t["text"] for t in self.main_agent().session.user_turns()]
            bad = check_verbatim(sections, said)
            if bad:
                raise ToolError("下面这些不是用户原话（核对时已忽略空白和标点）：" + "；".join(f"「{b[:60]}」" for b in bad)
                                + "。请改成原样摘抄用户说过的话（可以截取其中一段），或者删掉；缺的内容再问用户。")
            store = self.memory.store
            state = store.kv_get("active_interview") or {}
            name = (title or "").strip() or state.get("topic") or f"复盘-{self.clock.now():%Y%m%d-%H%M}"
            res = build_playbook_preview(store, self.clock, name, sections)
            cancel_review_interview(store)
            pid = res["preview_id"]
            ch = self.channels.get(self.origin or "")
            if ch is not None and hasattr(ch, "send_card"):
                try:
                    await self._emit_card(ch, res["card"], f"{res['body']}\n发送 /复盘 confirm {pid} 确认写入。")
                    return (f"预览已生成（id={pid}，目标 {res['rel_path']}），确认卡片会跟在你这条回复后面发给用户。"
                            f"请用一两句话告诉用户点卡片上的按钮确认写入或丢弃（也可以发 /复盘 confirm {pid}），不要再复述正文。")
                except Exception:
                    log.exception("发送 Playbook 预览卡失败（渠道 %s）", self.origin)
            return (f"预览已生成（id={pid}，目标 {res['rel_path']}），但这个渠道显示不了卡片。"
                    f"请把下面的正文给用户看，并告诉用户发 /复盘 confirm {pid} 确认写入：\n\n{res['body']}")

        def playbook_cancel() -> str:
            if cancel_review_interview(self.memory.store):
                return "已取消当前 /复盘 访谈，没有生成任何内容。"
            return "当前没有进行中的 /复盘 访谈。"

        # ---- D66 学习路径 / D67 测验 ----
        def quiz_start(topic: str = "") -> str:
            return self._quiz_begin(topic)["guide"]

        def quiz_next() -> str:
            agent = self.main_agent()
            try:
                return quiz_mod.next_item(self.memory.store, self.clock, event_index=len(agent.session.events),
                                          session_name=agent.session.path.name, vault_root=self.cfg.vault)
            except ValueError as e:
                raise ToolError(str(e))

        def quiz_hint() -> str:
            try:
                return quiz_mod.hint(self.memory.store)
            except ValueError as e:
                raise ToolError(str(e))

        def quiz_grade(result: str, quote: str = "", misconception: str = "") -> str:
            # 只在这道题出题之后用户亲口说的话（raw）里核对 quote；会话中途重置了就核对新会话的全部原话
            session = self.main_agent().session
            st = self.memory.store.kv_get(quiz_mod.KEY) or {}
            cur = st.get("current")
            item = st["items"][cur] if isinstance(cur, int) and cur < len(st.get("items") or []) else {}
            start = (item.get("asked_at") or 0) if item.get("session") == session.path.name else 0
            said = [t["text"] for t in session.user_turns(start)]
            try:
                return quiz_mod.grade(self.memory.store, self.clock, result=result, quote=quote,
                                      misconception=misconception, user_turns=said)
            except ValueError as e:
                raise ToolError(str(e))

        def quiz_cancel() -> str:
            return quiz_mod.cancel(self.memory.store)

        async def learn_path(goal: str, no_deadline: bool = False) -> str:
            try:
                res = await paths_mod.plan_path(self.memory.llm, self.memory.store, self.clock, goal,
                                                vault_root=self.cfg.vault, no_deadline=bool(no_deadline))
            except ValueError as e:
                raise ToolError(str(e))
            pid = res["preview_id"]
            self._drop_cards(set(res["superseded"]))
            hint = f"\n\n发 `/路径 confirm {pid}` 确认，或 `/路径 discard {pid}` 丢弃。"
            ch = self.channels.get(self.origin or "")
            if ch is not None and hasattr(ch, "send_card"):
                try:
                    await self._emit_card(ch, res["card"], res["markdown"] + hint)
                    return (f"路径预览会跟在你这条回复后面发给用户（id={pid}）。卡片内容：\n{res['markdown']}\n\n"
                            "用一两句话说明顺序的思路，提醒用户点卡片确认。不要复述整张卡片，也不要说卡片上没有的步骤。这份已经排好，不要为了微调再调一次 learn_path。")
                except Exception:
                    log.exception("发送学习路径预览卡失败（渠道 %s）", self.origin)
            return res["markdown"] + hint

        def path_show(task_id: str = "") -> str:
            try:
                return paths_mod.format_paths(self.memory.store, self.clock, task_id.strip())
            except ValueError as e:
                raise ToolError(str(e))

        def parse_path_goal(arg: str) -> dict | None:
            w = arg.split()
            if not w or w[0] in ("show", "看", "confirm", "确认", "discard", "丢弃"):
                return None
            return {"goal": arg}

        quotes = {"type": "array", "items": {"type": "string"}}

        def parse_feedback(arg: str) -> dict:
            w = arg.split()
            if len(w) != 2 or not w[0].isdigit():
                raise ToolError("用法：/feedback <item_id> <not_interested|to_read|deep_read|useful|useless>")
            return {"item_id": int(w[0]), "action": w[1]}

        return [
            Action("brief_feedback", "记录用户对早报条目的反馈（item_id 见早报）：not_interested / to_read / deep_read / "
                   "useful / useless。", brief_feedback, params(["item_id", "action"], item_id="integer", action="string"),
                   "/feedback", parse_feedback, auto=True),
            Action("brief_show", "查看某天已经发出的早报或晚间打卡原文（date 为 YYYY-MM-DD，默认今天；kind=morning|evening）。"
                   "用户问“今天早报说了什么”“昨天推的那篇”时用它。", brief_show,
                   params([], date="string", kind="string"), "/brief",
                   sub("show", "看", build=lambda r: {"date": r[0] if r else ""}), read_only=True),
            Action("papers_status", "查看顶会论文池（D63）：池子大小、已收录的会议届次、今天推了哪几篇。"
                   "用户问“论文池建好了吗”“收了哪些会议”时用它。", papers_status, params([]), "/papers", empty,
                   read_only=True),
            Action("papers_refresh", "立即在后台刷新顶会论文池（只读访问各会议官网，耗时较长）。用户明确要求刷新时才用。",
                   papers_refresh, params([]), "/papers", sub("refresh", "刷新")),
            Action("review_start", "开始 /复盘 访谈：用户想复盘、总结一次排错或实验的经验、沉淀成 Playbook 时调用。"
                   "返回访谈说明，照着说明一次问一个问题。topic 是用户提到的主题，没提就留空。", review_start,
                   params([], topic="string"), auto=True),
            Action("playbook_preview", "复盘访谈信息够了时，生成 Playbook 预览卡给用户确认。trigger / criteria / steps / "
                   "pitfalls 分别是触发场景、判断依据、操作步骤、踩过的坑，每一条都必须原样摘抄用户说过的话"
                   "（可以截取一段，不能改写），代码会逐条核对。只生成预览，写入 Vault 要用户自己确认。", playbook_preview,
                   params(["trigger", "steps"], title="string", trigger=quotes, criteria=quotes, steps=quotes,
                          pitfalls=quotes), auto=True),
            Action("playbook_cancel", "用户说不想复盘了、取消复盘时调用：结束当前 /复盘 访谈，不生成任何内容。",
                   playbook_cancel, params([]), "/复盘", sub("cancel", "取消"), auto=True),
            Action("quiz_start", "开始测验：用户说“考考我”“开始复习”“测一下我对 X 的掌握”时调用。topic 是主题或学习路径目标，"
                   "没指定就留空（考到期复习的概念）。返回测验说明，照着说明进行。", quiz_start,
                   params([], topic="string"), auto=True),
            Action("quiz_next", "测验中出下一题：返回概念和题型（代码定的，不能改），你按题型写一道具体的题。", quiz_next,
                   params([]), auto=True),
            Action("quiz_hint", "测验中用户要提示或卡住时，给提示之前必须先调用：返回这次该给到哪一级提示。", quiz_hint,
                   params([]), auto=True),
            Action("quiz_grade", "测验中用户作答后判分。result：correct / partial / incorrect / skipped；quote：原样摘抄用户的作答"
                   "（可截取，不能改写，代码会核对）；misconception：只在用户说出了错误论断时填（一句话写出这个错误认识）；答得不全、没答到要点不算误解，留空。", quiz_grade,
                   params(["result"], result="string", quote="string", misconception="string"), auto=True),
            Action("quiz_cancel", "用户说不考了、结束测验时调用，返回已答题目的小结。", quiz_cancel, params([]), "/测验",
                   sub("cancel", "取消", "结束"), auto=True),
            Action("path_show", "查看进行中的学习路径和每一步的达标情况（进度按当前掌握度现算）。task_id 留空看全部。", path_show,
                   params([], task_id="string"), "/路径",
                   lambda arg: {} if not arg.strip() else
                   ({"task_id": arg.split()[1] if len(arg.split()) > 1 else ""} if arg.split()[0] in ("show", "看") else None),
                   read_only=True),
            Action("learn_path", "规划学习路径：用户问“我想学 X 该怎么学”“学 X 要先会什么”时调用。只生成预览卡，"
                   "确认要用户自己点（或发 /路径 confirm）。goal 照抄用户的要求：想学什么、多久学完、学到什么程度都要带上，"
                   "不要概括掉，也不要把“三天”换算成日期（期限由代码从原话里认）。用户说了期限时，卡片确认后会一并建好学习目标，不用再调 goal_propose。"
                   "用户说现在不学、以后再学时传 no_deadline=true。同一个请求只调一次。已经有这条路径、用户只是要开始学或定期限时，"
                   "不要重新规划，用 path_show 拿到 id 再调 goal_propose。", learn_path,
                   params(["goal"], goal="string", no_deadline="boolean"), "/路径", parse_path_goal, auto=True),
        ], {}

    def _build_tools(self, extra, arxiv):
        tools = (
            self.memory.tools()
            + [make_skill_load_tool(self.memory.store, self.active_skill_state), make_self_docs_tool()]
            # D70 ⑨：coding sub-agent 有 shell、和用户同权限，属于开发者选项。没配工作区就不注册，模型也看不到它
            + ([make_delegate_tool(self)] if self.cfg.workspaces else [])
            + self.actions.tools()
            + trips_mod.make_travel_tools(self.plan_trip, self.revise_trip, show=self._show_trip_card)
            + list(extra)
        )
        if self.cfg.notes_roots:
            tools += make_note_tools(self.cfg.notes_roots, self.cfg.notes_write_dir)
        if arxiv:
            tools.append(make_arxiv_tool())
        # D70 ⑦：没开的模块，工具不给模型看（命令那头在 command() 里拦）
        on = getattr(self.cfg, "modules", None)
        return {t.name: t for t in tools if on is None or tool_module(t.name) in (None, *on)}

    def _register_builtin_jobs(self):
        start, end = self.cfg.quiet_hours
        heartbeat = Job(name="heartbeat", prompt=HEARTBEAT_PROMPT, kind="every", minutes=self.cfg.heartbeat_minutes,
                        active_hours=[end, start], idle_only=True, scratch=str(self.cfg.home / "HEARTBEAT.md"),
                        builtin=True, id="heartbeat")
        nightly = Job(name="nightly-maintenance", prompt="", kind="daily", at="03:30", handler="maintenance",
                      builtin=True, id="nightly")
        vault_nightly = Job(name="vault-nightly", prompt="", kind="daily", at="03:40", handler="vault_nightly",
                            builtin=True, id="vault-nightly")
        morning = Job(name="morning-brief", prompt="", kind="daily", at=self.cfg.morning_brief_at,
                      handler="morning_brief", builtin=True, id="morning-brief")
        evening = Job(name="evening-checkin", prompt="", kind="daily", at=self.cfg.evening_checkin_at,
                      handler="evening_checkin", builtin=True, id="evening-checkin")
        # 24 小时内的截止日 / 出发（第 3 条配额，不变量 5）。不调模型，安静时段不跑
        urgent = Job(name="urgent-check", prompt="", kind="every", minutes=60, active_hours=[end, start],
                     handler="urgent", builtin=True, id="urgent-check")
        metrics = Job(name="metrics-weekly", prompt="", kind="weekly", at="03:50", days=[0],
                      handler="metrics_weekly", builtin=True, id="metrics-weekly")
        # D63：每周查一次顶会官网有没有新一届 / 新一轮录用（只读，不高频轮询）
        venues = Job(name="venue-refresh", prompt="", kind="weekly", at="04:10", days=[0],
                     handler="venue_refresh", builtin=True, id="venue-refresh")
        # D73 ⑨：科研目标每周日夜里跑一轮（安静时段里跑，告警顺延进周一早报）
        wd, hh, mm = research_mod.WEEKLY_AT
        goal_weekly = Job(name="goal-weekly", prompt="", kind="weekly", at=f"{hh:02d}:{mm:02d}", days=[wd],
                          handler="goal_weekly", builtin=True, id="goal-weekly")
        morning.enabled = self.cfg.morning_brief != "off"        # D71 ⑨：用户可以一句话关掉
        evening.enabled = self.cfg.evening_checkin != "off"
        for job in (heartbeat, nightly, vault_nightly, morning, evening, metrics, urgent, venues, goal_weekly):
            job.next_run = first_run(job, self.clock.now(), self.scheduler.tz)   # 内置任务的 at 也按调度时区
            self.scheduler.jobs[job.id] = job

    def busy(self) -> bool:
        return bool(self.main_task and not self.main_task.done())

    def approval_channel(self):
        # coding sub-agent 运行期间审批改走飞书（D55 ③）：它的 shell 读得到本机接口的 token
        if self.coder_running() and "feishu" in self.channels:
            return self.channels["feishu"]
        name = self.origin if self.origin in self.channels else ("feishu" if "feishu" in self.channels else None)
        return self.channels.get(name) if name else next(iter(self.channels.values()), None)

    def coder_running(self) -> bool:
        return any(getattr(a, "name", "") == "coder" for a in self.active)

    def shutdown(self):
        """orbit stop：让 run_forever 退出（收尾：取消 run、等后台记忆任务、关渠道）。"""
        self.inbox.put_nowait(STOP)

    def command_catalog(self) -> list[dict]:
        """/help 和客户端补全用；没开的模块的命令不列（D71 ⑦：“+”菜单只列能用的）。"""
        on = getattr(self.cfg, "modules", None)
        return [{"cmd": c, "desc": d} for c, d in COMMANDS
                if on is None or command_module(c) in (None, *on)]

    def apply_settings(self, changed) -> list[str]:
        """把能立即生效的设置（settings.LIVE）同步到运行中的状态，返回已生效的键。早晚报时间顺带重排内置任务。
        被环境变量覆盖的键不动：实际生效的仍是环境变量里的值。"""
        applied = []
        jobs = {"PA_MORNING_BRIEF_AT": "morning-brief", "PA_EVENING_CHECKIN_AT": "evening-checkin"}
        switches = {"PA_MORNING_BRIEF": "morning-brief", "PA_EVENING_CHECKIN": "evening-checkin"}
        for key in changed:
            attr = LIVE.get(key)
            if attr is None or key in self.settings.external:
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
        return applied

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
            card = {"config": {"wide_screen_mode": True},
                    "header": {"title": {"tag": "plain_text", "content": "设置已更改"}},
                    "elements": [{"tag": "markdown", "content": text},
                                 {"tag": "action", "actions": [
                                     {"tag": "button", "text": {"tag": "plain_text", "content": "撤销"}, "type": "default",
                                      "value": {"kind": "config_undo", "action": "undo", **u}}]}]}
            try:
                await ch.send_card(card, text)
            except Exception:
                log.exception("发送撤销卡片失败")

    def settings_request(self, msg: dict) -> dict:
        """本机渠道的 settings_* 消息（D70 ⑥）。回复带上请求里的 req，前端用它对应请求和回复。
        只改文件、不调模型；校验失败回 error，文本直接给用户看。"""
        kind, req = msg.get("type"), msg.get("req")
        try:
            if kind == "settings_get":
                out = {"type": "settings", **self.settings.view(), "files": self.settings.files()}
            elif kind == "settings_set":
                changes = msg.get("changes")
                if not isinstance(changes, dict):
                    raise SettingsError("changes 要是 {设置项: 值}")
                res = self.settings.update(changes)
                out = {"type": "settings_result", **res, "applied": self.apply_settings(res["changed"])}
            elif kind == "config_file_get":
                out = {"type": "config_file", **self.settings.read_file(str(msg.get("name") or ""))}
            elif kind == "config_file_set":
                name = str(msg.get("name") or "")
                out = {"type": "config_file_result", **self.settings.write_file(name, str(msg.get("text") or ""))}
                if name == "autonomy.toml":      # 档位在内存里：写完马上重新读，不用重启
                    self.autonomy = self._load_autonomy()
            else:
                raise SettingsError(f"不认识的设置请求：{kind}")
        except SettingsError as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    def kb_request(self, msg: dict) -> dict:
        """本机渠道的 kb_* 消息（D70 ⑤）：桌面端看知识点、掌握度和图谱。只读 memory.db 和知识库文件。"""
        from .vault import kb
        kind, req = msg.get("type"), msg.get("req")
        store, root = self.memory.store, self.cfg.vault
        try:
            if kind == "kb_overview":
                out = {"type": "kb_overview", **kb.overview(store, self.clock, root)}
            elif kind == "kb_spot":
                out = {"type": "kb_spot", **kb.spot_detail(store, self.clock, root, str(msg.get("id") or ""))}
            elif kind == "kb_graph":
                out = {"type": "kb_graph", **kb.graph(store)}
            else:
                raise KeyError(f"不认识的知识库请求：{kind}")
        except KeyError as e:
            out = {"type": "error", "text": str(e.args[0] if e.args else e)}
        if req is not None:
            out["req"] = req
        return out

    def history_request(self, msg: dict) -> dict:
        """D71 ⑤：history（当前或归档会话的一页消息）/ history_sessions（归档会话列表）。只读会话日志。"""
        from . import history as hist
        kind, req = msg.get("type"), msg.get("req")
        sessions_dir = self.cfg.home / "sessions"
        current = self.main_agent().session.path
        try:
            if kind == "history":
                path = hist.session_path(sessions_dir, msg.get("session") or None, current)
                events = self.main_agent().session.events if path == current else Session(path).events
                before = msg.get("before")
                from .memory_view import refs_by_turn
                refs = refs_by_turn(self.memory.store, path.name)
                notes = judgments_mod.notes_of(self.memory.store, path.name)
                out = {"type": "history", "session": None if path == current else path.name,
                       **hist.page(hist.items(events, refs, notes), int(before) if before is not None else None,
                                   int(msg.get("limit") or hist.PAGE))}
            elif kind == "history_sessions":
                out = {"type": "history_sessions", "sessions": hist.list_sessions(sessions_dir, current)}
            else:
                raise ValueError(f"不认识的历史请求：{kind}")
        except (ValueError, TypeError) as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    def tasks_overview(self) -> dict:
        """D71 ③ 任务页：待办任务、即将到来的用户提醒、学习路径进度（现算，不写库）。"""
        from .tasks import list_tasks
        store = self.memory.store
        tasks = [{"id": t["id"], "kind": t["kind"], "goal": t["goal"], "space": t["space"], "status": t["status"],
                  "deadline": t.get("deadline"), "expires_at": t.get("expires_at")}
                 for t in list_tasks(store) if t["kind"] not in ("path", "goal")]   # 路径和目标各有自己的区块 / 页面
        reminders = []
        if hasattr(store, "reminder_rows"):
            rows = [r for r in store.reminder_rows(status="scheduled", limit=200)
                    if (job := self.scheduler.jobs.get(r["job_id"])) is not None and not job.builtin]
            reminders = [{"id": r["job_id"], "name": r["name"], "kind": r["handler"], "text": (r.get("text") or "")[:200],
                          "due_at": r["due_at"], "repeat": self.scheduler.jobs[r["job_id"]].kind != "once"}
                         for r in sorted(rows, key=lambda r: r["due_at"] or 0)]
        paths = []
        for t in paths_mod.active_paths(store):
            states = paths_mod.path_states(store, self.clock, t)
            paths.append({"id": t["id"], "goal": t["goal"], "done": sum(1 for s in states if s["ok"]), "total": len(states),
                          "steps": [{"title": s["title"], "ok": bool(s["ok"]), "seen": s["last_review"] is not None, "level": int(s["level"] or 0),
                                     "retention": round(float(s["R"]), 3)} for s in states]})
        return {"tasks": tasks, "reminders": reminders, "paths": paths}

    GOAL_ACTIONS = ("pause", "resume", "close")

    async def goals_request(self, msg: dict) -> dict:
        """D73 ⑰ 目标页：列表、详情和按钮。按钮是用户亲手点的，等同斜杠命令：走同一个 Action，不再弹审批。"""
        from . import goal_view
        kind, req = msg.get("type"), msg.get("req")
        store, perm = self.memory.store, self.autonomy.permission()
        try:
            if kind == "goals_overview":
                out = {"type": "goals_overview", **goal_view.overview(store, self.clock, perm)}
            elif kind == "goal_detail":
                out = {"type": "goal_detail", **goal_view.detail(store, self.clock, str(msg.get("id") or ""),
                                                                  vault=self.cfg.vault, permission=perm)}
            elif kind == "goal_action":
                gid, action = str(msg.get("id") or ""), str(msg.get("action") or "")
                if action in self.GOAL_ACTIONS:
                    text = await self.actions.call("goal_update", goal_id=gid, action=action)
                elif action == "level":
                    text = await self.actions.call("goal_level", goal_id=gid, level=str(msg.get("level") or ""))
                elif action == "run":
                    text = self._start_goal_run(gid)
                else:
                    raise ValueError(f"不认识的目标操作：{action}")
                out = {"type": "goal_result", "text": text, **goal_view.overview(store, self.clock, self.autonomy.permission())}
            else:
                raise ValueError(f"不认识的目标请求：{kind}")
        except (ValueError, ToolError) as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    def judgments_request(self, msg: dict) -> dict:
        """D81 ⑭ 判断页：列表、详情和按钮。按钮是用户亲手点的，等同 /判断 的子命令；页面不能改写结论，也不能直接重判——
        有新情况要在对话里说，走 judgment_update 那条带原话核对的路。整条删除不能恢复，前端先弹确认。"""
        from . import judgment_view
        kind, req = msg.get("type"), msg.get("req")
        store = self.memory.store
        try:
            if kind == "judgments_overview":
                out = {"type": kind, **judgment_view.overview(store, self.clock)}
            elif kind == "judgment_detail":
                version = msg.get("version")
                out = {"type": kind, **judgment_view.detail(store, self.clock, msg.get("topic"), int(version) if version is not None else None)}
            elif kind == "judgment_action":
                action, topic, card = str(msg.get("action") or ""), msg.get("topic"), str(msg.get("card") or "")
                if action == "mark":
                    text = record_mod.marked_text(record_mod.mark(store, self.clock, msg.get("prediction"), msg.get("result")))
                elif action == "auto":
                    text = record_mod.set_auto(store, self.clock, str(msg.get("category") or ""), msg.get("on") is True)
                elif action == "object":          # 不经 judgment_object：它会把结论附到正在跑的那一轮回复下面
                    text = judgments_mod.objected_text(judgments_mod.object_to(store, self.clock, topic, str(msg.get("quote") or "")))
                elif action == "delete":
                    text = self._judgment_command(f"delete {judgments_mod.need(store, topic)['topic']}")
                elif action == "discuss":       # 接下来几句话算在说它，用户就不用再解释是哪件事
                    judgments_mod.set_focus(store, self.main_agent().session.path.name, judgments_mod.need(store, topic)["topic"])
                    text = ""
                elif action in ("confirm", "discard") and card:
                    text = self._judgment_command(f"{action} {card}")
                else:
                    raise ValueError(f"不认识的判断操作：{action}")
                out = {"type": "judgment_result", "text": text, **judgment_view.overview(store, self.clock)}
            else:
                raise ValueError(f"不认识的判断请求：{kind}")
        except (TypeError, ValueError, ToolError) as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    async def _send_refs(self, channel: str, agent, turn: int):
        """D74 ⑦：回复发出去之后告诉桌面端这一轮参考了几条记忆（只有本机渠道接这个；飞书不发）。"""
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

    MEMORY_ACTIONS = ("edit", "disable", "enable", "space", "forget", "deny")

    async def memory_request(self, msg: dict) -> dict:
        """D74 ④ 记忆页：列表和按钮。按钮是用户亲手点的，等同敲 /memory、/dream、/决定（同一段代码，不再弹审批）；
        “忘掉”是物理删除，前端先弹确认。"""
        from . import memory_view
        kind, req = msg.get("type"), msg.get("req")
        store = self.memory.store
        view = {k: msg.get(k) for k in ("tab", "space", "q", "show", "offset") if msg.get(k) is not None}
        try:
            text = None
            if kind == "memory_action":
                action, mid = str(msg.get("action") or ""), msg.get("id")
                if action in self.MEMORY_ACTIONS:
                    if not isinstance(mid, int):
                        raise ValueError("缺少记忆 id")
                    arg = str(msg.get("arg") or "").strip()
                    if action in ("edit", "space") and not arg:
                        raise ValueError("缺少新内容" if action == "edit" else "缺少目标空间")
                    text = await self.memory_command(f"{action} {mid} {arg}".strip())
                elif action == "decision_retract":
                    text = await self.actions.call("decision_retract", decision_id=int(mid))
                elif action in ("dream_accept", "dream_discard"):
                    text = await self._dream_command("accept" if action == "dream_accept" else "discard")
                else:
                    raise ValueError(f"不认识的记忆操作：{action}")
            elif kind == "memory_refs":       # D74 ⑦ 对话里“本轮参考了 N 条记忆”展开
                from .history import NAME_RE
                session = msg.get("session") or self.main_agent().session.path.name
                if not NAME_RE.match(str(session)):
                    raise ValueError("没有这个会话")
                out = {"type": "memory_refs", "session": session, "turn": int(msg.get("turn")),
                       "items": memory_view.turn_refs(store, session, int(msg.get("turn")))}
                if req is not None:
                    out["req"] = req
                return out
            elif kind == "memory_graph":      # D78 轨道图：只读
                return {"type": "memory_graph", **memory_view.graph(store), **({"req": req} if req is not None else {})}
            elif kind != "memory_overview":
                raise ValueError(f"不认识的记忆请求：{kind}")
            out = {"type": "memory_overview", **memory_view.overview(store, **view),
                   "current_session": self.main.session.path.name if self.main else None}
            if text is not None:
                out["text"] = text
        except (ValueError, TypeError, ToolError) as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    CALENDAR_TTL = 600.0           # 画像页的日历缓存：来回切页面不重复下载

    async def profile_request(self, msg: dict) -> dict:
        """D76 我的画像（只读）：profile_overview / profile_spot 只读 memory.db；profile_calendar 要联网，
        本机渠道把它放在单独的任务里跑。日历只给起止时间，出错只给错误类型（订阅链接本身就是凭证，不能带出去）。"""
        from . import profile_view as pv
        kind, req = msg.get("type"), msg.get("req")
        store = self.memory.store
        try:
            if kind == "profile_overview":
                out = {"type": kind, **pv.overview(store, self.clock, quiet=self.cfg.quiet_hours,
                                                   modules=getattr(self.cfg, "modules", None),
                                                   jobs=list(self.scheduler.jobs.values()),
                                                   calendar=bool(self.cfg.cal_ics_urls))}
            elif kind == "profile_spot":
                out = {"type": kind, **pv.spot_detail(store, self.clock, str(msg.get("id") or ""))}
            elif kind == "profile_calendar":
                out = {"type": kind, **await self._profile_calendar()}
            else:
                raise ValueError(f"不认识的画像请求：{kind}")
        except (ValueError, ToolError) as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    async def _profile_calendar(self) -> dict:
        from . import profile_view as pv
        if not self.cfg.cal_ics_urls:
            return {"configured": False, "days": []}
        now = self.clock.now()
        try:
            if self._cal_texts is None or self.clock.time() - self._cal_texts[0] >= self.CALENDAR_TTL:
                self._cal_texts = (self.clock.time(), await trips_mod.fetch_ics_texts(self.cfg.cal_ics_urls, self.cal_fetcher))
            days = await asyncio.to_thread(pv.week_calendar, self._cal_texts[1], now, quiet=self.cfg.quiet_hours)
        except Exception as e:
            log.warning("画像页读取日历失败：%s", type(e).__name__)
            return {"configured": True, "error": type(e).__name__, "days": []}
        return {"configured": True, "days": days}

    async def labels_request(self, msg: dict) -> dict:
        """D74 A3 论文标注页：取下一篇、标注、撤回、抽新的一组。标注只进评测，不进画像。"""
        from .daily import labeling
        from .daily.sources import load_sources_config
        kind, req = msg.get("type"), msg.get("req")
        store = self.memory.store
        try:
            if "papers" not in (getattr(self.cfg, "modules", None) or {"papers"}):
                raise ValueError("论文早报模块没开，标注页用不了。")
            if kind == "labels_set":
                labeling.label(store, self.clock, str(msg.get("key") or ""), str(msg.get("interest") or ""),
                               goal_id=msg.get("goal_id") or None, goal_label=msg.get("goal_label") or None)
            elif kind == "labels_undo":
                labeling.undo_last(store)
            elif kind == "labels_batch":
                src = load_sources_config(self.cfg.home, getattr(self.cfg, "modules", None))
                await labeling.make_batch(store, self.clock, keywords=src["keywords"], embedder=self.memory.embedder)
            elif kind != "labels_overview":
                raise ValueError(f"不认识的标注请求：{kind}")
            out = {"type": "labels_overview", **labeling.overview(store)}
        except (ValueError, ToolError) as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    async def tasks_request(self, msg: dict) -> dict:
        """任务页的查询和按钮。按钮是用户亲手点的，等同斜杠命令：直接调同一个 Action（D57），不再弹审批。"""
        kind, req = msg.get("type"), msg.get("req")
        try:
            if kind == "tasks_overview":
                out = {"type": "tasks_overview", **self.tasks_overview()}
            elif kind == "tasks_update":
                action = str(msg.get("action") or "")
                if action not in ("done", "close"):
                    raise ValueError("只能标记完成或关闭")
                text = await self.actions.call("task_update", task_id=str(msg.get("id") or ""), action=action)
                out = {"type": "tasks_result", "text": text, **self.tasks_overview()}
            elif kind == "tasks_cancel_reminder":
                text = await self.actions.call("reminder_cancel", job_id=str(msg.get("id") or ""))
                out = {"type": "tasks_result", "text": text, **self.tasks_overview()}
            elif kind == "home":            # D79：顶栏和空白页的今日摘要，学习和生活放在一起，只读
                from . import home_view
                out = {"type": "home", **home_view.home(self.memory.store, self.clock,
                                                        modules=getattr(self.cfg, "modules", None),
                                                        jobs=list(self.scheduler.jobs.values()))}
            elif kind == "permission_set":
                out = {"type": "permission", "text": self.set_permission(str(msg.get("mode") or "")),
                       "mode": self.autonomy.permission()}
            else:
                raise ValueError(f"不认识的任务请求：{kind}")
        except (ValueError, ToolError) as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    def on_pair_attempt(self, channel: str, sender: str, text: str):
        """飞书里收到配对窗口内的 6 位数字（主循环里调用）。对了就绑定并立即生效；错了不回应发送者（可能是陌生人）。"""
        if not self.pairing.check(text):
            log.warning("飞书配对码不对（剩余 %s 次）", max(0, MAX_TRIES - self.pairing.tries) if self.pairing.active() else 0)
            return
        try:
            self.settings.update({"FEISHU_OWNER_OPEN_ID": sender})
        except SettingsError:
            log.exception("飞书配对成功但写设置失败")
            return
        ch = self.channels.get(channel)
        if ch is not None:
            ch.owner = sender
            self._spawn(ch.send("绑定成功：以后在这里和我说话就行。"), name="pair-ok")
        local = self.channels.get("local")
        if local is not None and hasattr(local, "notice"):
            self._spawn(local.notice("飞书已绑定。"), name="pair-notice")

    async def wizard_request(self, msg: dict) -> dict:
        """本机渠道的 wizard_* 消息（D70 首启向导）。测通会用用户刚填的 key 请求厂商接口，其余只读写本地文件。"""
        from . import onboarding as ob
        kind, req = msg.get("type"), msg.get("req")
        store = self.memory.store
        try:
            if kind == "wizard_state":
                out = {"type": "wizard", **ob.state(self.settings, store)}
            elif kind == "wizard_test_chat":
                out = {"type": "wizard_test", "what": "chat",
                       **await ob.test_chat(str(msg.get("provider") or ""), str(msg.get("api_key") or ""),
                                            str(msg.get("model") or ""), msg.get("base_url"))}
            elif kind == "wizard_test_embedding":
                out = {"type": "wizard_test", "what": "embedding",
                       **await ob.test_embedding(str(msg.get("provider") or ""), str(msg.get("api_key") or ""),
                                                 str(msg.get("model") or ""), msg.get("base_url"))}
            elif kind == "wizard_save_models":
                res = ob.save_models(self.settings, dict(msg.get("chat") or {}), msg.get("embedding") or None)
                out = {"type": "wizard_saved", **res}
            elif kind == "wizard_modules":
                mods = msg.get("modules")
                if not isinstance(mods, list):
                    raise SettingsError("modules 要是模块名列表")
                out = {"type": "wizard_saved", **ob.set_modules(self.settings, [str(m) for m in mods])}   # 模块要重启生效
            elif kind == "wizard_profile":
                res = ob.profile_submit(store, self.clock, dict(msg.get("answers") or {}), confirm=bool(msg.get("confirm")))
                if msg.get("confirm") and msg.get("keywords"):
                    res["keywords"] = ob.write_paper_keywords(self.settings, list(msg.get("keywords") or []))
                out = {"type": "wizard_profile", **res}
            elif kind == "wizard_test_feishu":
                out = {"type": "wizard_test", "what": "feishu",
                       **await ob.test_feishu(str(msg.get("app_id") or ""), str(msg.get("app_secret") or ""))}
            elif kind == "wizard_save_feishu":
                out = {"type": "wizard_saved", **self.settings.update(
                    {"FEISHU_APP_ID": str(msg.get("app_id") or ""), "FEISHU_APP_SECRET": str(msg.get("app_secret") or "")})}
            elif kind == "wizard_feishu_pair":
                running = "feishu" in self.channels
                out = {"type": "wizard_pair", "running": running,
                       **(self.pairing.start() if running else
                          {"hint": "飞书还没连上：先保存 App ID / App Secret，重启网关后再生成配对码"})}
            elif kind == "wizard_feishu_status":
                ch = self.channels.get("feishu")
                out = {"type": "wizard_pair", "running": ch is not None, "bound": bool(getattr(ch, "owner", None)),
                       "pairing": self.pairing.active()}
            elif kind == "wizard_finish":
                out = {"type": "wizard", **ob.finish(store, self.clock), **ob.state(self.settings, store)}
            else:
                raise SettingsError(f"不认识的向导请求：{kind}")
        except (SettingsError, ValueError) as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    def status_snapshot(self) -> dict:
        """给 pa 状态栏用：召回开关、飞书是否在线、下一个固定任务。"""
        jobs = [j for j in self.scheduler.jobs.values()
                if j.enabled and j.next_run and j.id not in ("heartbeat", "urgent-check")]
        nxt = min(jobs, key=lambda j: j.next_run) if jobs else None
        when = None
        if nxt:
            dt = datetime.fromtimestamp(nxt.next_run, self.clock.now().tzinfo)
            when = dt.strftime("%H:%M") if dt.date() == self.clock.now().date() else dt.strftime("%m-%d %H:%M")
        return {"recall": bool(self.memory.recall_enabled),
                "feishu": "feishu" in self.channels, "busy": self.busy(),
                "busy_origin": self.origin if self.busy() else None,
                "permission": self.autonomy.permission(), "permission_label": PERMISSION_MODES[self.autonomy.permission()],
                "tz": getattr(self.scheduler.tz, "key", None),   # 桌面端按用户时区显示时间（D50：本机时区不是用户时区）
                "modules": sorted(getattr(self.cfg, "modules", None) or []),
                "next_job": {"name": nxt.name, "at": when} if nxt else None}

    async def _mirror_proactive(self, text: str, source: str, delivered_by):
        """主动消息发到飞书之后，给在线的 pa 同步一份（D55 ⑤）。失败不影响已经发出的消息。"""
        local = self.channels.get("local")
        if local is None or local is delivered_by or not hasattr(local, "mirror"):
            return
        try:
            await local.mirror(text, source)
        except Exception:
            log.exception("同步主动消息到本机客户端失败")

    def forward_event(self, type_, data):
        """把 agent 事件转给发起这个 run 的渠道（只有 CLI 会渲染流式输出）。"""
        if type_ == "interim_reply":
            ch = self.channels[self.origin]   # pa 把 interim 和最终回复分开渲染：reply 表示这一轮结束
            self._spawn((ch.interim if hasattr(ch, "interim") else ch.reply)(data["text"]), name="interim_reply")
            return
        ch = self.channels.get(self.origin)
        if ch is not None and hasattr(ch, "on_event"):
            ch.on_event(type_, data)

    def _spawn(self, coro, name: str = "bg"):
        task = asyncio.create_task(coro, name=name)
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
        return self.cfg.home / "sessions" / f"main-{self.clock.now():%Y%m%d-%H%M%S}.jsonl"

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
            agent.on("before_run", self._judgment_context)
            agent.on("before_run", self._interrupt_note)
            agent.on("run_end", self.memory.after_run)
            agent.on("before_tool", make_skill_guard(self.active_skill_state))
            agent.on("before_tool", self.approvals.hook(agent, self._policy("main"), self.approval_channel))
            agent.on("event", self.forward_event)
            agent.on("event", self.tracer.agent_event_hook())
            self.main = agent
        return self.main

    def system_prompt(self, proactive=False) -> str:
        skills = [] if proactive else list_active_skills(self.memory.store)
        return build_personal_prompt(
            self.cfg.home, self.memory.core_prompt(), today=self.clock.now().date(),
            proactive=proactive, skills=skills, coding=bool(self.cfg.workspaces),
        )

    def needs_reset(self, session: Session) -> bool:
        last = session.last_activity()
        if last is None:
            return False
        now = self.clock.now()
        then = datetime.fromtimestamp(last, now.tzinfo)   # 和 now 同一时区，04:00 重置按用户时区算
        if now - then > timedelta(hours=self.cfg.idle_reset_hours):
            return True
        boundary = now.replace(hour=self.cfg.daily_reset_hour, minute=0, second=0, microsecond=0)
        if boundary > now:
            boundary -= timedelta(days=1)
        return then < boundary <= now

    def rotate(self, reason="manual"):
        """换新会话；旧会话在后台整理进长期记忆（facts 补完、episodes、概念图谱）。"""
        old = self.main_agent().session
        path = self._new_session_path()
        (self.cfg.home / "sessions" / "CURRENT").write_text(path.name, encoding="utf-8")
        self.main = None
        if old.transcript():
            self.memory.spawn(self.memory.archive(old), f"archive:{old.path.name}")
        log.info("session rotated (%s): %s -> %s", reason, old.path.name, path.name)

    async def _run_main(self, text: str, channel: str, *, from_user: bool = True):
        """from_user=False：系统替用户发起的一轮（比如 /复盘 的访谈说明），不记 raw，不会被当成用户原话。"""
        # trace 预览会落进 PA_HOME/logs/traces.jsonl：原话里有密钥 / 证件号就脱敏（不变量 10，12-12 防呆测试）
        preview = self.memory.store.redact_sensitive(text[:120])
        with self.tracer.span("run", "main", attrs={"channel": channel, "input": preview}) as sp:
            agent = self.main_agent()
            local = self.channels.get("local")
            via = None if channel.startswith("local") else channel
            if local is not None and hasattr(local, "relay") and via and from_user:
                await local.relay("user", text, via)      # D71 ⑤：桌面端实时显示飞书上的对话（TUI 只显示一行提示）
            replay_from = len(agent.session.events)          # 含这一轮的 system prompt 变化，回放时一起看
            sp.set_attr("session", self._rel_home(agent.session.path))
            agent.set_system_prompt(self.system_prompt())   # core memory 和 active skill 列表改动从这一轮生效
            self.origin = channel
            self.active = [agent]
            self.active_skill_state.clear()
            start_idx = len(agent.session.events)
            run_err = None
            _CARDS.set([])      # 这一轮跑在自己的 Task 里，不用复位
            self.stopped = []
            self._turn_judgment, self._turn_from_user = None, from_user
            try:
                self.pending_undo.clear()
                reply = await agent.run(text, from_user=from_user, meta={"via": via} if via else None)
                skill_res = finish_skill_run(
                    self.memory.store, self.clock, self.active_skill_state,
                    session_name=agent.session.path.name,
                    new_events=agent.session.events[start_idx:],
                )
                if skill_res and skill_res["ok"] == 0:
                    reply = f"{reply}\n\n[Skill「{skill_res['skill']}」执行出现拦截或异常，已记录修订提议：{skill_res['error']}]"
                reply = self._with_judgment(reply, agent.session.path.name, start_idx)
                await self.channels[channel].reply(reply)
                await self._send_refs(channel, agent, start_idx)
                if local is not None and hasattr(local, "relay") and via:
                    await local.relay("assistant", reply, via)
                await self._flush_cards()
                await self._send_undo_cards(channel)
                if from_user:
                    await self._maybe_suggest(channel, text, agent.session.events[start_idx:])
            except asyncio.CancelledError:
                run_err = "cancelled"
                sp.set_status("cancelled")
                await self.channels[channel].reply("[已停止]")
                await self._return_unanswered(channel)
            except Exception as e:  # 模型或网络出错：告诉用户，进程不退出
                run_err = f"{type(e).__name__}: {e}"
                sp.set_status("error", run_err)
                log.exception("main run failed")
                try:
                    from .onboarding import brief_error
                    await self.channels[channel].reply(f"[出错了] {brief_error(e, timeout=None)}")
                except Exception:   # 渠道自己也挂了（比如飞书发送失败）：至少别让异常从 run 里漏出去
                    log.exception("发送错误提示也失败了（渠道 %s）", channel)
            finally:
                await self._flush_cards()       # 中断或出错时，已经生成的预览照样给用户看
                if self.active_skill_state.get("name"):
                    finish_skill_run(
                        self.memory.store, self.clock, self.active_skill_state,
                        session_name=agent.session.path.name,
                        new_events=agent.session.events[start_idx:],
                        run_error=run_err,
                    )
                self.active = []
                sp.set_attr("events", [replay_from, len(agent.session.events)])
                self._flush_notes()

    def stop_run(self, *, keep_queue: bool = False) -> bool:
        """用户中断正在跑的一轮（Esc / 停止按钮 / /stop）。发起的渠道有输入框时，先让 agent 把没回答的插话留着，
        停下来之后退回输入框；没有输入框的（飞书）照旧写进会话日志。
        排着队的消息也一起退回：用户说停，就不该紧接着又跑起下一条。keep_queue=True（选了“打断当前任务”）时队列照常往下走。"""
        if not self.busy():
            return False
        if hasattr(self.channels.get(self.origin), "return_input"):
            if not keep_queue:
                self.stopped_queue = [i.text for i in self.followups if i.channel == self.origin]
                self.followups = [i for i in self.followups if i.channel != self.origin]
            self.stopped = list(self.active)     # 停止过程中 coder 会从 active 里摘掉，先记下来
            for a in self.stopped:
                a.hold_inbox = True
        self.main_task.cancel()
        return True

    async def _return_unanswered(self, channel: str):
        agents, self.stopped = self.stopped, []
        queued, self.stopped_queue = self.stopped_queue, []
        texts = [t for a in agents for t in a.take_unanswered()] + queued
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

    def _interrupt_note(self, _text: str) -> str:
        """before_run 钩子：上一个任务是被这句话打断的。不说明的话，日志里是两条连着的用户消息，模型会把被打断的也接着做完。"""
        after, self._after_interrupt = self._after_interrupt, False
        return "\n<interrupted>用户打断了上一个任务来说下面这句话。先处理这句；没做完的部分不要自己接着做，除非用户要求。</interrupted>" if after else ""

    async def _maybe_suggest(self, channel: str, text: str, new_events):
        """顺带建议（D70 ⑧）：时机由代码判断，跟在回复后面发一张带按钮的卡片。出错只记日志，不影响对话。"""
        if getattr(self.cfg, "suggestions", "on") == "off":
            return
        try:
            s = suggest_mod.pick(self.memory.store, self.clock, text=text, new_events=new_events,
                                 lead=self.memory.last_lead, modules=getattr(self.cfg, "modules", None))
            ch = self.channels.get(channel)
            if s is None or ch is None or not hasattr(ch, "send_card"):
                return
            await ch.send_card(suggest_mod.card(s, channel), s["text"])
            suggest_mod.mark_shown(self.memory.store, self.clock, s["key"])
        except Exception:
            log.exception("顺带建议失败")

    def _rel_home(self, path: Path) -> str:
        try:
            return Path(path).relative_to(self.cfg.home).as_posix()
        except ValueError:
            return str(path)

    def _trace_replay(self, trace_id: str) -> str:
        """/trace replay：按 run span 上记的会话文件和事件区间，从会话日志重放这一次 run。"""
        from .trace_view import session_events
        spans = self.tracer.get_trace(trace_id)
        root, events, why = session_events(self.cfg.home, spans)
        if events is None:
            return f"trace {trace_id} {why}，无法回放。"
        store = self.memory.store
        usage = store.usage_rows(trace_id=trace_id) if hasattr(store, "usage_rows") else []
        return render_replay(trace_id, root, events, usage)

    async def trace_request(self, msg: dict) -> dict:
        """本机渠道的 trace_overview / trace_detail（D82 执行轨迹页）：只读轨迹、会话日志和 token 记账，不调模型。"""
        from . import trace_view as tv
        kind, req = msg.get("type"), msg.get("req")
        try:
            spans = await asyncio.to_thread(self.tracer.all_spans)      # 最多约 10 MB，别卡住对话
            live = [dict(s) for s in self.tracer.open.values()]
            if kind == "trace_overview":
                out = tv.overview(self.memory.store, self.clock, spans, live, show=str(msg.get("show") or "all"),
                                  routine=bool(msg.get("routine")), limit=msg.get("limit"))
            elif kind == "trace_detail":
                tid = str(msg.get("id") or "")
                logs = await asyncio.to_thread(self.tracer.trace_logs, tid)
                out = tv.detail(self.memory.store, self.clock, self.cfg.home, spans, live, tid, logs)
            else:
                raise ValueError(f"不认识的轨迹请求：{kind}")
            out = {"type": kind, **out}
        except ValueError as e:
            out = {"type": "error", "text": str(e)}
        if req is not None:
            out["req"] = req
        return out

    def _flush_notes(self):
        if self.pending_notes and not self.busy():
            session = self.main_agent().session
            for note in self.pending_notes:
                # 判断不是关于用户的事实（D81）：标上 tainted，整理 episode 时只留占位，不会混进长期记忆
                extra = {"tainted": True} if note.startswith("[提醒 · judgment") else {}
                session.add_message({"role": "assistant", "content": note}, **extra)
            self.pending_notes.clear()

    # ---------------- 入口 ----------------
    def submit(self, item: Inbound):
        self.inbox.put_nowait(item)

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
        for ch in self.channels.values():
            await ch.start(self)
        # 开机补发放到后台：补一份早报要抓 arXiv / RSS / 邮件再逐条过隔离分读器，要好几分钟。
        # 以前在这里同步 await，收件箱整段时间不处理，pa 连上之后发什么都卡住（2026-12-08）
        if self.setup_missing:      # 没有模型：补发早报、心跳这些都跑不了，等向导配好、重启之后再说
            log.warning("模型未配置（缺 %s），网关以设置模式启动", ", ".join(self.setup_missing))
            ticker = asyncio.create_task(asyncio.Event().wait())
        else:
            self._spawn(self._startup_catch_up(), name="startup-catch-up")
            ticker = asyncio.create_task(self.scheduler.run_forever())
        try:
            while True:
                item = await self.inbox.get()
                if item is STOP:   # 只认内部的停止信号：任何渠道发 /exit 都不能把常驻网关关掉
                    break
                try:   # 一条消息出错只影响它自己：常驻网关不能因为一条命令退出（飞书和定时任务会跟着停）
                    await self.handle(item)
                except Exception:
                    log.exception("处理消息失败（渠道 %s）：%s", item.channel, item.text[:80])
        finally:
            ticker.cancel()
            if self.busy():
                self.main_task.cancel()
            await self.memory.drain()
            for ch in list(self.channels.values()):
                try:
                    await ch.stop()
                except Exception:
                    log.exception("关闭渠道 %s 失败", getattr(ch, "name", "?"))
            loop.set_exception_handler(prev_handler)

    async def handle(self, item: Inbound):
        text = item.text.strip()
        asked = judgments_mod.as_request(text)
        if asked:                      # /判断 <问题>：先由主 agent 整理成卡片，当成用户说的一句话处理
            text = asked               # item 留着原话：排队后退回输入框的应该是用户敲的那一句
        if text.startswith("/"):
            # 先执行命令，再找回复对象：pa 的连接可能在排队期间断开了（2026-12-08：这里抛 KeyError 把网关整个带崩，
            # 那笔 /记账 也没记上）。命令照常执行，回复对象不在就只记日志
            token = _CARDS.set([])
            try:
                await self._handle_command(text, item)
            finally:
                _CARDS.reset(token)
            return
        if self.setup_missing:
            await self.channels[item.channel].reply(setup_hint(self.setup_missing))
            return
        if not self.busy() and has_active_profile_init(self.memory.store):
            res = advance_profile_init(self.memory.store, self.clock, text)
            await self.channels[item.channel].reply(res["message"])
            return
        if self.busy():
            running = bool(self.active and self.active[-1].running)
            if item.if_busy == "steer" and running:
                self.active[-1].steer(text)   # 正在干活：插进下一个 step（有 sub-agent 时发给 sub-agent）
            elif item.if_busy == "interrupt" and running and self.origin == item.channel:   # 只能打断自己发起的
                self._hold(dataclasses.replace(item, if_busy="queue", interrupted=True), first=True)
                self.stop_run(keep_queue=True)
            else:                             # 用户选了排队；或者 agent 已经停了、回复还在发送：等这个 run 结束后当新消息处理
                self._hold(item)
            return
        self._start_main(text, item.channel, item=item)

    async def _handle_command(self, text: str, item: Inbound):
        try:
            result = await self.command(text, channel=item.channel)
        except NotConfigured as e:     # 设置模式下要用模型的命令（/brief、/dream……）
            result = str(e)
        ch = self.channels.get(item.channel)
        if ch is None:
            log.warning("命令 %s 已执行，但发起的渠道 %s 已断开，结果没有送达：%s",
                        self.memory.store.redact_sensitive(text[:40]), item.channel,
                        str(result)[:120].replace("\n", " "))
            return
        await ch.reply(result)
        await self._flush_cards()
        kickoff, self._kickoff = self._kickoff, None
        if kickoff is not None and not self.busy():   # /复盘 这类命令：回完提示后由 agent 接着往下聊
            self._start_main(kickoff, item.channel, from_user=False)

    def _start_main(self, text: str, channel: str, *, from_user: bool = True, item: Inbound | None = None):
        if self.needs_reset(self.main_agent().session):
            self.rotate("idle/daily")
        self._after_interrupt = bool(item and item.interrupted)
        if item and item.ref and hasattr(self.channels.get(channel), "turn_started"):
            self.channels[channel].turn_started(item.ref)
        self.main_task = asyncio.create_task(self._run_main(text, channel, from_user=from_user))
        self.main_task.add_done_callback(self._requeue_followups)

    def _requeue_followups(self, _task):
        items, self.followups = self.followups, []
        for item in items:
            self.inbox.put_nowait(item)
        for channel in {i.channel for i in items}:
            self._notify_queue(channel)

    async def command(self, text: str, *, channel: str | None = None) -> str:
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        module = command_module(cmd)
        if module and module not in getattr(self.cfg, "modules", {module}):
            return disabled_hint(module)
        if cmd == "/space":          # D79 去掉了手动切换；老习惯敲了就说明白
            return "不用切换空间了：学习和生活的记忆由我自动分类，每句话按内容决定以哪边为主。分错了可以在记忆页改，或发 /memory space <id> 学习|生活|通用。"
        out = await self.actions.dispatch(cmd, arg)   # 命令即工具（D57）：和模型工具走同一个函数
        if out is not None:
            return out
        if cmd == "/trip":
            return await self._trip_command(arg, channel=channel)
        if cmd == "/stop":
            return "正在停止…" if self.stop_run() else "没有正在运行的任务。"
        if cmd == "/new":
            if self.busy():
                return "有任务在运行，先 /stop。"
            self.rotate("manual")
            return "已开始新会话，旧会话正在后台整理进长期记忆。"
        if cmd == "/memory":
            return await self.memory_command(arg)
        if cmd == "/profile":
            return self._profile_command(arg)
        if cmd == "/context":
            return self.context_report()
        if cmd == "/reflect":
            ids = await self.memory.spawn(self.memory.reflect(force=True), "reflection")
            return f"反思完成，新增 {len(ids or [])} 条归纳。"
        if cmd == "/dream":
            return await self._dream_command(arg)
        if cmd == "/inspect":
            if arg.startswith("metrics"):
                from .metrics import compute_metrics, format_metrics
                days = arg.removeprefix("metrics").strip()
                days = int(days) if days.isdigit() and int(days) > 0 else 7
                now = self.clock.time()
                return format_metrics(compute_metrics(self.memory.store.db, since=now - days * 86400, until=now + 1))
            from .inspector import export_inspect
            path = export_inspect(self.memory, self.cfg.home / "inspect.html", metrics_dir=self.cfg.home / "metrics")
            return f"记忆检查页已导出：{path}（纯文本指标：/inspect metrics [天数]）"
        if cmd == "/graph":
            return self._graph_command(arg)
        if cmd == "/brief":
            brief = await self.run_morning_brief(deliver=False)
            return brief["text"] if brief else "生成早报失败。"
        if cmd == "/checkin":
            checkin = await self.run_evening_checkin(deliver=False)
            return checkin["text"] if checkin else "生成晚间打卡失败。"
        if cmd in ("/沉淀", "/spot"):
            return await self._spot_command(arg, channel=channel)
        if cmd == "/复盘":
            return self._review_command(arg, channel=channel)
        if cmd == "/测验":
            return self._quiz_command(arg, channel=channel)
        if cmd == "/路径":
            return self._path_command(arg)
        if cmd == "/目标":
            return self._goal_command(arg)
        if cmd == "/决定":
            return self._decision_command(arg)
        if cmd == "/判断":
            return self._judgment_command(arg)
        if cmd == "/skill":
            return await self._skill_command(arg, channel=channel)
        if cmd == "/vault":
            return self._vault_command(arg)
        if cmd == "/autonomy":
            if arg == "reload":
                self.autonomy = self._load_autonomy()
                return "已重新读取 autonomy.toml。\n" + self.autonomy.describe(self.tools)
            sub, _, rest = arg.partition(" ")
            if sub == "mode":
                if not rest.strip():
                    return f"权限模式：{PERMISSION_MODES[self.autonomy.permission()]}。用法：/autonomy mode 标准|每步都问|只读"
                try:
                    return self.set_permission(rest.strip())
                except ValueError as e:
                    return str(e)
            return self.autonomy.describe(self.tools)
        if cmd == "/trace":
            sub, _, rest = arg.partition(" ")
            if sub == "replay":
                return self._trace_replay(rest.strip()) if rest.strip() else "用法：/trace replay <trace_id>"
            return self.tracer.format_report(arg)
        return "可用命令：\n" + "\n".join(f"- {c}  {d}" for c, d in COMMANDS)

    def _trip_for(self, ts: float) -> str | None:
        return trips_mod.trip_for_date(self.memory.store, ts, self.clock.now().tzinfo)

    async def _trip_context(self, p: dict) -> tuple[list[dict], list[dict]]:
        """日历冲突（给预览卡，带标题）和忙碌时段（给差旅 agent，只有时间，不变量 7）。"""
        conflicts: list[dict] = []
        if self.cfg.cal_ics_urls:
            try:
                texts = await trips_mod.fetch_ics_texts(self.cfg.cal_ics_urls, self.cal_fetcher)
                conflicts = trips_mod.calendar_conflicts(texts, p["start"], p["days"], self.clock.now().tzinfo)
                p["calendar_checked"] = True
            except Exception as e:   # 日历挂了不影响出草稿（落后时先砍的就是冲突检查）
                log.warning("行程冲突检查读取日历失败：%r", e)
                p["calendar_error"] = type(e).__name__
        busy = [{"date": c["date"], "start": c["time"].split("–")[0], "end": c["time"].split("–")[1]}
                for c in conflicts if not c["all_day"]]
        return conflicts, busy

    async def plan_trip(self, text: str) -> dict:
        """/trip 和 travel_plan 工具共用：解析 → （补参数）→ 日历冲突 → 差旅 agent（D58）→ 预览。不落任务。"""
        today = self.clock.now().date()
        p = trips_mod.parse_request(text, today)
        if p["missing"]:
            p = await trips_mod.fill_params(self.memory.llm, text, today, p)
        p = trips_mod.validate(p, today)
        p["origin"] = p.get("origin") or self.cfg.home_city
        p["hotel_tier"] = tier_from_text(text)          # 住宿档次只决定参考价区间，没提就用默认档（D58 ⑬）
        conflicts, busy = await self._trip_context(p)
        overlaps = trips_mod.overlapping_trips(self.memory.store, p["start"], p["end"])
        prefs = extract_prefs(text)
        try:   # 只看生活和通用里的偏好（D40 / D78）
            hits = await self.memory.retriever.search(f"出行 交通 住宿 偏好 {p['place']}", k=5, kinds=("fact",),
                                                      spaces=("life", "global"), touch=False, log=False,
                                                      min_relevance=self.memory.min_relevance)
            prefs += [h.text for h in hits]
        except Exception as e:
            log.warning("行程偏好检索失败：%r", e)
        pid = trips_mod.new_preview_id()
        p["plan_id"] = pid          # 差旅会话 PA_HOME/trips/<plan_id>.jsonl，后面修改都接着它
        res = await self.travel.plan(p, pid, busy=busy, prefs=prefs)
        markdown = trips_mod.render_markdown(p, conflicts, overlaps, res["body"])
        return trips_mod.save_preview(self.memory.store, p, markdown, pid=pid)

    async def revise_trip(self, trip_id: str, feedback: str) -> dict:
        """改行程：trip_id 可以是待确认的预览，也可以是已确认的行程。日期 / 天数变了先由代码重新解析。"""
        store, trip_id = self.memory.store, trip_id.strip()
        replaces = None
        payload = store.kv_get(f"trip_preview:{trip_id}")
        if payload:
            params_ = payload["params"]
            replaces = payload.get("replaces")
        else:
            t = trips_mod.get_task(store, trip_id)
            if t is None or t["kind"] != "trip":
                raise ValueError(f"找不到行程或预览 {trip_id}")
            params_, replaces = dict(t["constraints"]), t["id"]
        if not params_.get("plan_id"):
            raise ValueError("这份行程是 D58 之前生成的，没有差旅会话可以接着改；请重新 /trip 规划")
        today = self.clock.now().date()
        p = {**params_, "start": datetime.strptime(params_["start"], "%Y-%m-%d").date(),
             "depart": datetime.strptime(params_.get("depart") or "08:00", "%H:%M").time(), "notes": []}
        p = trips_mod.validate(trips_mod.revise_params(p, feedback, today), today)
        p["hotel_tier"] = tier_from_text(feedback) or p.get("hotel_tier")
        conflicts, busy = await self._trip_context(p)
        overlaps = trips_mod.overlapping_trips(store, p["start"], p["end"], exclude=replaces)
        res = await self.travel.revise(p["plan_id"], p, feedback, busy=busy)
        markdown = trips_mod.render_markdown(p, conflicts, overlaps, res["body"])
        if payload and payload.get("status") == "pending":
            trips_mod.discard_preview(store, trip_id)      # 旧预览作废，只留最新的一份
        return trips_mod.save_preview(store, p, markdown, replaces=replaces)

    async def _emit_card(self, ch, card: dict, text_fallback: str):
        """确认卡片一律跟在回复后面（12-22 issue：以前工具一执行就发，卡片总是抢在 agent 说话之前弹出来）。
        主会话的一轮、一条斜杠命令各有自己的队列（_CARDS），回复发出去之后由 _flush_cards 发；
        不在这两种场景里（早报、定时任务），或者对方收到回复就断开（orbit cmd / ask），就立即发。"""
        queue = _CARDS.get()
        if queue is None or getattr(ch, "cards_before_reply", False):
            await ch.send_card(card, text_fallback=text_fallback)
        else:
            queue.append((ch, card, text_fallback))

    @staticmethod
    def _drop_cards(preview_ids: set[str]):
        """同一轮里又出了一份同主题的预览：还在排队的旧卡片不再发（D77 ⑩）。"""
        queue = _CARDS.get()
        if queue and preview_ids:
            queue[:] = [q for q in queue if not any(
                (b.get("value") or {}).get("preview_id") in preview_ids
                for e in q[1].get("elements", []) for b in e.get("actions", []))]

    async def _flush_cards(self):
        """发排队的卡片。发不出去就退回纯文本（正文里有 confirm / discard 命令），不能让预览悄悄消失。"""
        queue = _CARDS.get()
        while queue:
            ch, card, text = queue.pop(0)
            try:
                await ch.send_card(card, text_fallback=text)
            except Exception as e:
                log.warning("卡片发送失败，改发文字：%r", e)
                try:
                    await ch.reply(text)
                except Exception:
                    log.exception("卡片的文字版也没发出去")

    async def _show_card(self, card: dict, text_fallback: str) -> bool:
        """工具出了预览卡（决定、目标）：发给发起这一轮的渠道；渠道不支持或发送失败返回 False，由主 agent 转述。"""
        ch = self.channels.get(self.origin) if self.origin else None
        if ch is None or not hasattr(ch, "send_card"):
            return False
        try:
            await self._emit_card(ch, card, text_fallback)
        except Exception as e:
            log.warning("预览卡发送失败：%r", e)
            return False
        return True

    async def _show_trip_card(self, res: dict) -> bool:
        """travel_plan / travel_revise 工具出了预览：卡片直接发给发起这一轮的渠道（飞书是带按钮的卡片）。"""
        ch = self.channels.get(self.origin) if self.origin else None
        if ch is None or not hasattr(ch, "send_card"):
            return False
        hint = f"\n\n发 `/trip confirm {res['preview_id']}` 存为行程，或 `/trip discard {res['preview_id']}` 丢弃。"
        try:
            await self._emit_card(ch, res["card"], res["markdown"] + hint)
        except Exception as e:      # 卡片发不出去就退回让主 agent 转述
            log.warning("行程预览卡发送失败：%r", e)
            return False
        return True

    async def _trip_command(self, arg: str, *, channel: str | None = None) -> str:
        store = self.memory.store
        sub, _, rest = arg.partition(" ")
        rest = rest.strip()
        try:
            if not arg:
                return trips_mod.list_trips_text(store)
            if sub == "confirm" and rest:
                t = trips_mod.commit_preview(store, self.clock, self.cfg.home, rest)
                return (f"已存为行程 `{t['id']}`：{t['goal']}。出发前一天早报会提醒；"
                        f"行程期间的账会自动关联。看草稿：/trip show {t['id']}")
            if sub == "discard" and rest:
                return "已丢弃这份行程预览。" if trips_mod.discard_preview(store, rest) else f"找不到待确认的预览 {rest}。"
            if sub == "show" and rest:
                t = trips_mod.get_task(store, rest)
                if t is None or t["kind"] != "trip":
                    return f"找不到行程 {rest}。"
                return trips_mod.format_trip(store, self.cfg.home, t)
            if sub in ("done", "cancel") and rest:
                t = trips_mod.finish_trip(store, self.clock, rest, "done" if sub == "done" else "closed")
                return f"行程 {t['id']} 已{'结束' if sub == 'done' else '取消'}。"
            if sub == "revise":
                tid, _, feedback = rest.partition(" ")
                if not tid or not feedback.strip():
                    return "用法：/trip revise <预览或行程 id> 修改意见"
                res = await self.revise_trip(tid, feedback.strip())
            else:
                res = await self.plan_trip(arg)
        except ValueError as e:
            return str(e)
        hint = f"\n\n发 `/trip confirm {res['preview_id']}` 存为行程，或 `/trip discard {res['preview_id']}` 丢弃。"
        ch = self.channels.get(channel) if channel else None
        if ch is not None and hasattr(ch, "send_card"):   # 有卡片的渠道：草稿在卡片里，回复只留操作提示，免得发两遍
            await self._emit_card(ch, res["card"], res["markdown"] + hint)
            return f"行程预览已发出（{res['preview_id']}）。" + hint.strip()
        return res["markdown"] + hint

    async def _spot_command(self, arg: str, *, channel: str | None = None) -> str:
        if not arg:
            return "用法：/沉淀 <概念名称> | /沉淀 confirm <preview_id> | /沉淀 discard <preview_id>"
        sub, _, rest = arg.partition(" ")
        if sub == "confirm" and rest.strip():
            if not self.cfg.vault:
                return "未配置 PA_VAULT，无法写入 Vault。"
            res = commit_spot_preview(self.cfg.vault, self.memory.store, self.clock, rest.strip())
            if res.get("written"):
                return f"已写入 Spot：{res['path']}"
            if res.get("reason") == "not_reviewable":
                return f"「{res.get('title', '')}」不是可复习概念（环境变量/路径/工具名/配置项），已拒绝写入。"
            return f"未覆盖（{res.get('reason')}）：请手动确认。"
        if sub == "discard" and rest.strip():
            return "已丢弃草稿。" if discard_preview(self.memory.store, rest.strip()) else "未找到该草稿。"
        ctx = ""
        if self.main is not None:
            ctx = "\n".join(m["text"][:300] for m in self.main.session.transcript()[-4:])
        preview = await propose_spot(
            self.memory.llm, self.memory.store, self.clock,
            concept=arg, context_text=ctx, vault_root=self.cfg.vault,
        )
        if preview.get("rejected"):
            return f"「{preview.get('title', '')}」不是可复习概念（环境变量/路径/工具名/配置项），不生成 Spot。"
        head = f"已生成 Spot 预览（{preview['op']}，id=`{preview['preview_id']}`）→ `{preview['rel_path']}`"
        hint = f"发送 `/沉淀 confirm {preview['preview_id']}` 确认写入。"
        ch = self.channels.get(channel) if channel else None
        if ch is not None and hasattr(ch, "send_card"):
            await self._emit_card(ch, preview["card"], f"{preview['markdown']}\n{hint}")
            if not getattr(ch, "cards_before_reply", False):   # 正文在卡片里，回复不再贴一遍
                return f"{head}\n\n点下面卡片上的按钮确认，或{hint}"
        return f"{head}\n\n{preview['markdown']}\n{hint}"

    def _review_command(self, arg: str, *, channel: str | None = None) -> str:
        """/复盘 [主题]：登记访谈、回一句提示，然后由主 agent 用自然语言提问（D64）。
        /复盘 cancel 走 playbook_cancel（Action）；/复盘 confirm 只有用户能发，不做成工具。"""
        sub, _, rest = arg.partition(" ")
        if sub == "confirm" and rest.strip():
            if not self.cfg.vault:
                return "未配置 PA_VAULT，无法写入 Playbook。"
            res = commit_playbook_preview(self.cfg.vault, self.memory.store, self.clock, rest.strip())
            return (f"Playbook 已写入 `{res['path']}`（id={res['playbook_id']}）"
                    if res.get("written") else f"未写入（{res.get('reason')}）")
        if sub == "confirm":
            return "用法：/复盘 confirm <预览 id>（预览 id 在预览卡上，形如 ppv-xxxxxxxx）"
        if self.busy():
            return "有任务在运行，等它结束（或先 /stop）再开始复盘。"
        try:
            res = self._review_begin(arg)
        except ToolError as e:
            return str(e)
        topic = res["topic"] or "待定"
        if channel is None:     # 不是从渠道来的（测试直接调 command）：只登记，不启动对话
            return f"已开始 /复盘 访谈（主题：{topic}）。"
        self._kickoff = res["guide"]
        return (f"开始 /复盘 访谈（主题：{topic}）。没听懂可以直接问，想跳过某个问题就说跳过，"
                f"随时可以说“不复盘了”或发 /复盘 cancel。")

    def _quiz_command(self, arg: str, *, channel: str | None = None) -> str:
        """/测验 [主题|路径]：登记测验、回一句提示，然后由主 agent 一题一题地问（D67，仿 /复盘）。
        /测验 cancel 走 quiz_cancel（Action）。"""
        if self.busy():
            return "有任务在运行，等它结束（或先 /stop）再开始测验。"
        try:
            res = self._quiz_begin(arg)
        except ToolError as e:
            return str(e)
        if channel is None:     # 测试直接调 command：只登记，不启动对话
            return f"已开始测验（{res['scope']}，{res['n']} 题）。"
        self._kickoff = res["guide"]
        return (f"开始测验：{res['scope']}，共 {res['n']} 题。可以说“给点提示”、说“跳过”，"
                f"随时说“不考了”或发 /测验 cancel。")

    def _quiz_begin(self, topic: str) -> dict:
        if has_active_profile_init(self.memory.store):
            raise ToolError("当前正在进行 /profile 冷启动引导，请先完成或发送 `/profile cancel` 取消后再测验。")
        try:
            return quiz_mod.begin(self.memory.store, self.clock, topic,
                                  session_name=self.main_agent().session.path.name, vault_root=self.cfg.vault)
        except ValueError as e:
            raise ToolError(str(e))

    def _path_command(self, arg: str) -> str:
        """/路径 confirm|discard <id>：只有用户能发（D66 ③），不做成工具；规划和查看走 Action。"""
        sub, _, rest = arg.partition(" ")
        pid, _, option = rest.strip().partition(" ")
        if sub in ("confirm", "确认") and pid:
            try:
                res = self._commit_path(pid, with_goal=option.strip() not in ("plain", "不设期限"))
            except ValueError as e:
                return str(e)
            return paths_mod.describe_commit(res)
        if sub in ("discard", "丢弃") and pid:
            return "已丢弃这份路径预览。" if paths_mod.discard_path(self.memory.store, pid) else f"找不到待确认的路径预览 {pid}。"
        return "用法：/路径 <目标> | show [id] | confirm <预览 id> [不设期限] | discard <预览 id>"

    def _commit_path(self, pid: str, *, with_goal: bool) -> dict:
        """路径确认（命令和卡片按钮共用）。说了期限就一并建学习目标；建不成（满 5 个、期限已过）不影响路径（D77 ⑥）。"""
        res = paths_mod.commit_path(self.cfg.vault, self.memory.store, self.clock, pid)
        if with_goal and res.get("id") and res.get("deadline"):
            try:
                res.update(learning_mod.start_for_path(self.memory.store, self.clock, res["id"], res["goal"], res["deadline"]))
            except (ValueError, ToolError) as e:
                res["goal_error"] = str(e)
        return res

    def _goal_command(self, arg: str) -> str:
        """/目标 confirm|discard <草稿 id>：只有用户能发（D73 ⑭），不做成工具；查看、暂停、改档位走 Action。"""
        sub, _, rest = arg.partition(" ")
        pid = rest.strip()
        if sub in ("confirm", "确认", "开始") and pid:
            try:
                return self._describe_goal_commit(self._commit_goal(pid))
            except ValueError as e:
                return str(e)
        if sub in ("discard", "丢弃") and pid:
            return "已丢弃这份目标草稿。" if goals_mod.discard(self.memory.store, pid) else f"找不到待确认的目标草稿 {pid}。"
        if sub in ("run", "跑") and pid:
            return self._start_goal_run(pid)
        return goals_mod.GOAL_USAGE

    def _commit_goal(self, pid: str) -> dict:
        """目标草稿确认（命令和卡片按钮共用）：科研目标顺带写研究卡片骨架和空文献表。"""
        res = goals_mod.commit(self.memory.store, self.clock, pid)
        if res.get("id") and res["template"] == "research":
            try:
                card = research_mod.ensure_card(self.cfg.vault, self.memory.store, self.clock,
                                                goals_mod.get_goal(self.memory.store, res["id"]))
                res["card"] = card.get("card")
            except Exception:
                log.exception("研究卡片写入失败（目标 %s）", res["id"])
        elif res.get("id") and res["template"] == "learning":
            learning_mod.fit_cap(self.memory.store, self.clock, res["id"])
        return res

    def _start_goal_run(self, goal_id: str) -> str:
        """/目标 run：用户要求的立即跑一轮。后台跑（要几十秒），结果按用户提醒发（不占主动消息配额）。"""
        try:
            g = goals_mod.get_goal(self.memory.store, goal_id)
        except ToolError as e:
            return str(e)
        if g["constraints"].get("template") != "research":
            return "现在只有科研跟踪目标能手动跑一轮。"
        if g["status"] != "active":
            return f"目标 {g['id']} 现在是 {g['status']}，先 /目标 resume {g['id']}。"
        if self._goal_task is not None and not self._goal_task.done():
            return "已经有一轮跟踪在跑了，跑完会把结果发给你。"
        self._goal_task = asyncio.create_task(self.run_goal_tracking("manual", goal_ids=[g["id"]]), name="goal-run")
        self.background.add(self._goal_task)
        self._goal_task.add_done_callback(self.background.discard)
        return (f"开始跑「{g['goal']}」的一轮跟踪（顶会池 + arXiv，最多细看 {g['constraints'].get('max_per_run', 15)} 篇），"
                "跑完把结果发给你。")

    async def run_goal_tracking(self, trigger: str, *, goal_ids=None) -> list[dict]:
        """D73 ②：逐个跑进行中的科研目标。每个目标一个 trace，方便按 trace 记成本；单个目标失败不影响别的。"""
        store = self.memory.store
        goals = [g for g in goals_mod.live_goals(store, "research") if g["status"] == "active"
                 and (goal_ids is None or g["id"] in goal_ids)]
        if trigger == "catch_up":
            due = {g["id"] for g in research_mod.due_for_weekly(store, self.clock)}
            goals = [g for g in goals if g["id"] in due]
        results = []
        for i, g in enumerate(goals):
            if i and self.goal_arxiv is not None:
                await self.clock.sleep(3)          # arXiv API 要求请求之间至少隔 3 秒
            tid = self.tracer.new_trace_id()
            try:
                with self.tracer.span("goal", g["id"], trace_id=tid, attrs={"trigger": trigger}):
                    res = await research_mod.run_goal(
                        store, self.clock, self.quarantine_llm, g, vault=self.cfg.vault, embedder=self.memory.embedder,
                        arxiv_fetch=self.goal_arxiv, permission=self.autonomy.permission(), trigger=trigger, trace_id=tid,
                        sleep=self.clock.sleep)
            except Exception as e:
                log.exception("目标 %s 的跟踪失败", g["id"])
                research_mod.fail_run(store, self.clock, g["id"], f"{type(e).__name__}: {e}")
                if trigger == "manual":
                    await self.deliver_user(f"「{g['goal']}」这轮跟踪没跑成（{type(e).__name__}），细节在日志里。", "goal-run")
                continue
            results.append(res)
            if trigger == "manual":       # 用户要的：周报和告警直接回给用户，不再进早报
                ids = {a["id"] for a in res["alerts"]}
                texts = [a["text"] for a in research_mod.pending_alerts(store) if a["id"] in ids]
                ok, _ = await self.deliver_user("\n\n".join([res["digest"], *texts]), "goal-run")
                if ok:
                    research_mod.mark_alerts(store, self.clock, ids, "sent")
                    research_mod.mark_briefed(store, self.clock, {"run_ids": [res["run_id"]]})
        return results

    @staticmethod
    def _describe_goal_commit(res: dict) -> str:
        if not res.get("id"):
            return f"这份草稿没有建成目标（{res.get('reason')}）。"
        tail = ((f"研究卡片在知识库 {res['card']}，把假设和实验设计补上，对照会更准。" if res.get("card") else "")
                + f"每周日夜里查一轮，周一早报里给你周报；想现在就看可以发 /目标 run {res['id']}。"
                if res["template"] == "research"
                else "每天的计划会按剩余天数分摊这条路径。")
        return f"目标已开始：`{res['id']}` {res['goal']}。{tail}/目标 pause {res['id']} 可以随时暂停。"

    def _decision_command(self, arg: str) -> str:
        """/决定 confirm|discard <预览 id>：只有用户能发（D73 ④），模型只能提议。confirm 后面可以带 照做 / 没照做（D81 ⑧）。"""
        sub, _, rest = arg.partition(" ")
        pid, _, how = rest.strip().partition(" ")
        followed = {"照做": True, "没照做": False}.get(how.strip())
        if sub in ("confirm", "确认") and pid:
            try:
                return self._describe_decision_commit(decisions_mod.commit(self.memory.store, self.clock, pid, followed))
            except ValueError as e:
                return str(e)
        if sub in ("discard", "丢弃") and pid:
            return "好，不记。" if decisions_mod.discard(self.memory.store, pid) else f"找不到待确认的决定预览 {pid}。"
        return goals_mod.DECISION_USAGE

    @staticmethod
    def _describe_decision_commit(res: dict) -> str:
        if not res.get("id"):
            return f"这份预览已经处理过了（{res.get('reason')}）。"
        tail = f"，取代了 #{res['replaced']}" if res.get("replaced") else ""
        return f"已记下决定 #{res['id']}：{res['conclusion']}{tail}。前提有变时我会提醒你重新考虑。"

    # ---------------- 独立判断（D81） ----------------
    async def _judgment_context(self, text: str) -> str:
        """before_run 钩子：这句话说到以前判断过的事，就把那条判断带进这一轮。认不认得出由代码按向量和“刚说过”决定，不调模型。"""
        if not self._turn_from_user:
            return ""
        store = self.memory.store
        try:
            if not judgments_mod.any_current(store):
                return ""
            try:
                vec = (await self.memory.embedder.embed([text]))[0]     # 和记忆召回是同一句话，向量有缓存
            except Exception:
                vec = None
            d, attach = judgments_mod.pick(store, self.main_agent().session.path.name, text, vec)
        except Exception:
            log.exception("查找相关判断失败")
            return ""
        if d is None:
            return ""
        self._turn_judgment = {"d": d, "attach": attach}
        return "\n" + judgments_mod.context_block(store, d, self.clock.now().tzinfo)

    def _cite_judgment(self, d: dict):
        self._turn_judgment = {"d": d, "attach": True}

    def _with_judgment(self, reply: str, session: str, turn: int) -> str:
        """回复下面由代码附上原结论：模型怎么说都改不了这一行。它不进会话日志，另记一份给历史页用。"""
        seen = self._turn_judgment
        if not seen or not seen["attach"]:
            return reply
        store = self.memory.store
        try:
            d = judgments_mod.current(store, seen["d"]["topic"])        # 这一轮里可能刚更新过、或者被删了
            if d is None:
                return reply
            note = judgments_mod.footer(d, self.clock.now().tzinfo, updating=judgments_mod.next_update(store, d["topic"]) is not None,
                                        caved=d["id"] == seen["d"]["id"] and bool(judgments_mod.CAVED.search(reply)))
            judgments_mod.log_ref(store, self.clock, session, turn, d, note)
            return f"{reply}\n\n{note}"
        except Exception:
            log.exception("附上判断结论失败")
            return reply

    async def _judged_for(self, conclusion: str) -> dict | None:
        """要记的决定 Orbit 是不是判断过（⑧）。查不成只是卡片上少两个按钮，不挡记决定。"""
        try:
            return await judgments_mod.for_decision(self.memory.store, self.memory.embedder, conclusion)
        except Exception:
            log.exception("给决定找相关判断失败")
            return None

    def _begin_judgment(self, p: dict) -> bool:
        """这一类放过权就不等用户点（⑫）。「每步都问」「只读」模式下照样等。"""
        return self._turn_from_user and record_mod.auto_start(self.memory.store, self.autonomy.permission(), p) \
            and "judging" in self._start_judgment(p["preview_id"])

    async def _show_judgment_card(self, card: dict, text_fallback: str, replaced: str | None) -> bool:
        if replaced:
            self._drop_cards({replaced})
        return await self._show_card(card, text_fallback)

    def _judgment_command(self, arg: str) -> str:
        """只有用户能发的几个：开始判断、丢弃卡片、整条删除、放权；还有看成绩。"""
        sub, _, rest = arg.partition(" ")
        rest, store = rest.strip(), self.memory.store
        if sub in ("record", "成绩"):
            return record_mod.format_record(store, self.clock)
        if sub in ("auto", "放权"):
            name, _, switch = rest.partition(" ")
            on = {"on": True, "开": True, "off": False, "关": False}.get(switch.strip().lower())
            if on is None:
                return judgments_mod.USAGE
            try:
                return record_mod.set_auto(store, self.clock, record_mod.parse_category(name), on)
            except ToolError as e:
                return str(e)
        if sub in ("confirm", "确认") and rest:
            return judgments_mod.describe_start(self._start_judgment(rest))
        if sub in ("discard", "丢弃") and rest:
            return "好，不判断了。" if judgments_mod.discard(store, rest) else f"找不到等着确认的判断卡片 {rest}。"
        if sub in ("delete", "删除") and rest.lstrip("#").isdigit():
            try:
                d = judgments_mod.delete(store, rest.lstrip("#"))
            except ToolError as e:
                return str(e)
            return f"已删除判断 #{d['topic']}（{d['question']}），包括它的历史和你的异议。对话记录里说过的话还在。"
        return judgments_mod.USAGE

    def _start_judgment(self, pid: str) -> dict:
        try:
            p = judgments_mod.start(self.memory.store, pid)
        except ValueError as e:
            return {"reason": str(e)}
        self._spawn(self._run_judgment(p), name=f"judgment:{pid}")
        return {"judging": p["question"]}

    async def _run_judgment(self, p: dict):
        """后台单独判断。结果当成用户要的消息发（不占主动消息配额）；失败就把卡片放回去，让用户能再点一次。"""
        store, pid = self.memory.store, p["preview_id"]
        try:
            with self.tracer.span("judgment", pid):
                p = {**p, **await judgment_evidence.gather(
                    p, planner=self.judge_llm, reader=self.quarantine_llm, store=store, embedder=self.memory.embedder,
                    roots=self._judgment_roots(), arxiv=self.judge_arxiv, retriever=self.memory.retriever, sleep=self.clock.sleep)}
                body = await self._decide(p)
            try:
                vec = (await self.memory.embedder.embed([p["question"]]))[0]
            except Exception:
                log.exception("判断的问题没算出向量，再问到时认不出来")
                vec = None
            d = judgments_mod.save_new(store, self.clock, p, body, vec)
            judgments_mod.set_status(store, pid, "done", topic=d["topic"])
        except Exception as e:
            log.exception("判断失败：%s", pid)
            judgments_mod.set_status(store, pid, "pending")
            await self.deliver_user(f"这次没判断成（{type(e).__name__}）：{p['question']}\n发 /判断 confirm {pid} 可以再试一次。", "judgment")
            return
        text = judgments_mod.render(store, d, self.clock.now().tzinfo)
        try:
            near = await judgments_mod.related_decisions(store, self.memory.embedder, vec) if vec is not None else []
        except Exception:
            near = []
        if near:
            text += "\n\n你以前记过相关的决定，判断时没有参考它，你对照一下：\n" + "\n".join(f"- #{x['id']} {x['conclusion']}" for x in near)
        await self._deliver_judgment(d, text)

    async def _decide(self, p: dict) -> dict:
        """初稿 + 审阅。模型名和判断者不一样才算独立审阅。"""
        reviewer = self.review_llm
        independent = reviewer is not None and getattr(reviewer, "model", None) != getattr(self.judge_llm, "model", None)
        return await judgment_review.decide(self.judge_llm, p, review_llm=reviewer, independent=independent)

    def _judgment_roots(self) -> list:
        """判断前能查的笔记：可读的学习目录加知识库；一个包含另一个时只留外层，免得同一份笔记算两次。"""
        roots = [Path(r).resolve() for r in [*self.cfg.notes_roots, *([self.cfg.vault] if self.cfg.vault else [])]]
        return [r for i, r in enumerate(roots) if r not in roots[:i] and not any(r != o and r.is_relative_to(o) for o in roots)]

    async def _deliver_judgment(self, d: dict, text: str):
        ok, _ = await self.deliver_user(text, "judgment")
        if not ok:           # 没有在线的客户端：照样记进主会话，打开对话就能看到
            self.pending_notes.append(f"[提醒 · judgment · {fmt_time(self.clock.now())}] {text}")
            self._flush_notes()
        judgments_mod.set_focus(self.memory.store, self.main_agent().session.path.name, d["topic"])

    async def _start_judgment_update(self, change: dict) -> str:
        judgments_mod.queue_update(self.memory.store, change)
        self._spawn_updates(change["topic"])
        return (f"新内容已经拿去重新判断（{judgments_mod.KINDS[change['kind']]}），结果出来会单独发给用户。"
                "现在只说一句收到、正在重新判断；不要预告结论，也不要评价这条新内容会不会改变结论。")

    def _spawn_updates(self, topic: int):
        if topic not in self._judging:
            self._judging.add(topic)
            self._spawn(self._run_judgment_updates(topic), name=f"judgment_update:{topic}")

    async def _run_judgment_updates(self, topic: int):
        """一条一条重判排队的新内容。判断者看不到旧结论，也不知道这是重判。"""
        store = self.memory.store
        try:
            while change := judgments_mod.next_update(store, topic):
                res = None
                try:
                    p, new = judgments_mod.next_packet(judgments_mod.need(store, topic), change)
                    with self.tracer.span("judgment", f"update:{topic}"):
                        body = await self._decide(p)
                    res = judgments_mod.settle(store, self.clock, change, p, new, body)
                except ToolError:
                    log.info("判断 #%s 在重判期间被删掉了", topic)
                    return
                except Exception as e:
                    log.exception("判断 #%s 重判失败", topic)
                    await self.deliver_user(f"判断 #{topic} 这次没有重新判断成（{type(e).__name__}），原来的结论先不变。把新情况再说一次就会重试。",
                                            "judgment")
                judgments_mod.drop_update(store, topic)
                if res:
                    await self._deliver_judgment(res["judgment"], judgments_mod.render_update(store, res, self.clock.now().tzinfo))
        finally:
            self._judging.discard(topic)

    def resume_judgments(self):
        """网关上次退出时没跑完的判断接着跑：用户已经点过开始了。"""
        record_mod.backfill(self.memory.store, self.clock)
        cards, topics = judgments_mod.unfinished(self.memory.store)
        for p in cards:
            self._spawn(self._run_judgment(p), name=f"judgment:{p['preview_id']}")
        for topic in topics:
            self._spawn_updates(topic)

    def _review_begin(self, topic: str) -> dict:
        """/复盘 命令和 review_start 工具共用：检查互斥、登记访谈，返回给 agent 的说明。"""
        if has_active_profile_init(self.memory.store):
            raise ToolError("当前正在进行 /profile 冷启动引导，请先完成或发送 `/profile cancel` 取消后再启动 /复盘。")
        if quiz_mod.has_active_quiz(self.memory.store):
            raise ToolError("当前正在测验，请先考完或发 /测验 cancel 再开始 /复盘。")
        session = self.main_agent().session.path.name
        return begin_review_interview(self.memory.store, self.clock, topic, session_name=session)

    def _profile_command(self, arg: str) -> str:
        """用户画像查看、编辑与冷启动命令（CLI / 飞书通用）。"""
        store = self.memory.store
        sub, _, rest = arg.partition(" ")
        sub_low = sub.strip().lower()
        rest = rest.strip()
        try:
            if not sub_low or sub_low == "show":
                return format_profile(store)
            if sub_low == "add":
                blk, _, text = rest.partition(" ")
                if not blk or not text.strip():
                    return "用法：/profile add <p|f|pref|user_profile|current_focus|proactive_prefs> <内容>"
                return profile_add(store, self.clock, blk, text)
            if sub_low == "edit":
                parts = rest.split(None, 2)
                if len(parts) < 3 or not parts[1].isdigit():
                    return "用法：/profile edit <p|f|pref> <行号> <新内容>"
                return profile_edit(store, self.clock, parts[0], int(parts[1]), parts[2])
            if sub_low in ("rm", "del", "delete"):
                parts = rest.split()
                if len(parts) != 2 or not parts[1].isdigit():
                    return "用法：/profile rm <p|f|pref> <行号>"
                return profile_remove(store, parts[0], int(parts[1]))
            if sub_low == "clear":
                if not rest:
                    return "用法：/profile clear <user_profile|current_focus|proactive_prefs>（防误触需写完整块名）"
                return profile_clear(store, rest)
            if sub_low == "cancel":
                return "已取消当前 /profile 冷启动引导。" if cancel_profile_init(store) else "当前没有进行中的画像引导。"
            if sub_low == "confirm":
                res = commit_profile_init(store)
                return f"画像已写入（{', '.join(res['updated'])}），下一轮对话生效。"
            if sub_low == "init":
                if has_active_interview(store):
                    return "当前正在进行 /复盘 访谈，请先完成或发送 `/复盘 cancel` 取消后再启动冷启动。"
                reset = "--reset" in rest.split()
                res = start_profile_init(store, self.clock, reset=reset)
                return f"开始用户画像冷启动引导（共 {res['total']} 题，随时可用 `/profile cancel` 退出）。\n{res['question']}"
            if sub_low == "import":
                if has_active_interview(store):
                    return "当前正在进行 /复盘 访谈，请先完成或发送 `/复盘 cancel` 取消后再导入画像。"
                tokens = rest.split()
                reset = "--reset" in tokens
                apply_now = "--apply" in tokens
                path_tokens = [t for t in tokens if t not in ("--reset", "--apply")]
                raw_path = " ".join(path_tokens).strip() or None
                allowed_roots = [self.cfg.home, *self.cfg.notes_roots]
                if self.cfg.vault:
                    allowed_roots.append(self.cfg.vault)
                res = import_profile_seed(
                    store,
                    self.clock,
                    default_path=self.cfg.home / "USER_SEED.md",
                    allowed_roots=allowed_roots,
                    raw_path=raw_path,
                    reset=reset,
                    apply=apply_now,
                )
                return res["message"]
        except ValueError as e:
            return str(e)
        return (
            "用法：/profile [show] | /profile add <p|f|pref> <内容> | /profile edit <p|f|pref> <行号> <新内容> | "
            "/profile rm <p|f|pref> <行号> | /profile clear <user_profile|current_focus|proactive_prefs> | "
            "/profile init [--reset] | /profile import [path] [--reset] [--apply] | /profile confirm | /profile cancel"
        )

    async def _dream_command(self, arg: str) -> str:
        """手动触发、查看、采纳或丢弃 /dream 画像归并提议。"""
        store = self.memory.store
        sub, _, rest = arg.partition(" ")
        sub_low = sub.strip().lower()
        rest = rest.strip()
        try:
            if sub_low == "show":
                prop = get_pending_dream(store)
                return format_dream_proposal(prop) if prop else "当前没有待确认的 /dream 画像提议。"
            if sub_low == "discard":
                ok = discard_dream_proposal(store, rest or None)
                return "已忽略该画像归并提议。" if ok else "当前没有待处理的 /dream 提议。"
            if sub_low == "accept":
                indices: list[int] | None = None
                proposal_id: str | None = None
                if rest:
                    if rest.startswith("drm-"):
                        proposal_id = rest
                    else:
                        raw_nums = [x.strip() for x in rest.replace("，", ",").split(",") if x.strip()]
                        if not raw_nums or not all(x.isdigit() for x in raw_nums):
                            return "用法：/dream accept [1,2 | proposal_id]"
                        indices = [int(x) for x in raw_nums]
                res = apply_dream_proposal(store, self.clock, proposal_id, indices=indices)
                return f"已采纳 {res['count']} 条画像提议（更新：{', '.join(res['updated_blocks'])}），下一轮对话生效。"
            if sub_low in ("", "run"):
                existing = get_pending_dream(store)
                if existing and sub_low != "run":
                    return (
                        "已有待确认的画像提议（如需强制重新生成请用 `/dream run`）：\n\n"
                        + format_dream_proposal(existing)
                    )
                prop = await self.memory.spawn(self.memory.dream(force=True, min_new_memories=1), "dream")
                if not prop:
                    return "已完成画像整理：当前没有需要写入核心画像的新变更。"
                return format_dream_proposal(prop)
        except ValueError as e:
            return str(e)
        return "用法：/dream [run|show|accept [1,2]|discard]"

    def _graph_command(self, arg: str) -> str:
        """概念图谱与复习池巡检/清理命令：支持查询、list、prune 与 rm（手工剔除并永久忽略）。"""
        store = self.memory.store
        sub, _, rest = arg.partition(" ")
        sub_low = sub.strip().lower()
        rest = rest.strip()
        if sub_low == "list":
            return format_graph_inventory(store)
        if sub_low == "prune":
            apply_now = "--apply" in rest.split()
            res = prune_dirty_concepts(store, apply=apply_now)
            dc, ds = res["dirty_concepts"], res["dirty_spots"]
            if not dc and not ds:
                return "当前 concepts 和 spots 中没有命中过滤规则的脏条目。"
            lines = [f"{'已清理' if apply_now else '检测到可清理'}脏条目（concepts {len(dc)} 条，spots {len(ds)} 条）："]
            for c in dc[:20]:
                lines.append(f"- [concept] {c['name']}（原因：{c['reason']}）")
            for s in ds[:20]:
                lines.append(f"- [spot] {s['title']}（原因：{s['reason']}）")
            if not apply_now:
                lines.append("\n发送 `/graph prune --apply` 执行清理（仅清数据库索引，不删除 Vault 原文件）。")
            return "\n".join(lines)
        if sub_low in ("rm", "del", "delete", "dismiss"):
            if not rest:
                return "用法：/graph rm <概念名称>（从复习池、旧概念表与候选箱移除并永久忽略）"
            res = dismiss_concept(store, rest)
            return (
                f"已移除「{res['name']}」并加入忽略名单"
                f"（清理 spot={res['removed_spots']}，concept={res['removed_concepts']}，"
                f"候选箱={'是' if res['removed_candidate'] else '否'}）。"
            )
        return self.memory.graph.describe(arg)

    async def _skill_command(self, arg: str, *, channel: str | None = None) -> str:
        sub, _, rest = arg.partition(" ")
        if sub == "propose":
            return await self._skill_propose(rest.strip(), channel=channel)
        if sub == "discard" and rest.strip():
            row = self.memory.store.db.execute("SELECT status FROM skills WHERE name = ?", (rest.strip(),)).fetchone()
            if not row or row["status"] != "proposed":
                return f"没有待审批的 Skill：{rest.strip()}。已启用的请用 /skill disable。"
            disable_skill(self.memory.store, rest.strip())
            return f"已放弃 Skill 提议：{rest.strip()}"
        if sub == "approve" and rest.strip():
            try:
                res = approve_skill(self.memory.store, self.clock, rest.strip())
                return f"已审批启用 Skill：{res['name']}"
            except ValueError as e:
                return str(e)
        if sub == "disable" and rest.strip():
            try:
                res = disable_skill(self.memory.store, rest.strip())
                return f"已停用 Skill：{res['name']}"
            except ValueError as e:
                return str(e)
        rows = self.memory.store.db.execute("SELECT name, status, tools_json, version FROM skills ORDER BY name").fetchall()
        promotable = list_promotable_playbooks(self.memory.store)
        lines = ["Skills 列表："] if rows else ["暂无 Skill。Playbook 复用 >= 2 次且都有用后可以升级。"]
        for r in rows:
            lines.append(f"- {r['name']} [{r['status']}] v{r['version']} tools={r['tools_json']}")
        if promotable:
            lines.append("\n可升级的 Playbook：")
            for pb in promotable:
                lines.append(f"- {pb['id']} {pb['title']}（uses={pb['uses']}, helpful={pb['helpful']}）→ `/skill propose {pb['id']}`")
        lines.append("\n用法：/skill propose <playbook_id> · /skill approve <name> · /skill discard <name> · /skill disable <name>")
        return "\n".join(lines)

    async def _skill_propose(self, playbook_id: str, *, channel: str | None = None) -> str:
        """D49：用户触发的 playbook → SKILL.md 升级。门槛先用代码检查（不达标不调模型），
        起草交给后台模型，白名单只保留已注册工具，生成后是 proposed 状态，必须再经 /skill approve 或卡片审批。"""
        store = self.memory.store
        if not playbook_id:
            promotable = list_promotable_playbooks(store)
            if not promotable:
                return "用法：/skill propose <playbook_id>。目前没有达到升级门槛的 Playbook（复用 >= 2 次且都有用）。"
            return "用法：/skill propose <playbook_id>。可升级的：" + "、".join(f"{p['id']}（{p['title']}）" for p in promotable)
        pb = store.db.execute("SELECT * FROM playbooks WHERE id = ?", (playbook_id,)).fetchone()
        if not pb:
            return f"找不到 Playbook：{playbook_id}。用 /skill 查看可升级的 Playbook。"
        if pb["status"] != "active":
            return f"Playbook「{pb['title']}」当前状态是 {pb['status']}，只有 active 的 Playbook 能升级。"
        if int(pb["uses"] or 0) < 2 or int(pb["helpful"] or 0) < 2:
            return (f"Playbook「{pb['title']}」还没达到升级门槛：需要复用 >= 2 次且有用 >= 2 次"
                    f"（当前 uses={pb['uses']}, helpful={pb['helpful']}）。")
        existing = store.db.execute(
            "SELECT name, status FROM skills WHERE playbook_id = ? AND status IN ('proposed', 'active')", (playbook_id,)
        ).fetchone()
        if existing:
            return f"这个 Playbook 已经有 Skill「{existing['name']}」（{existing['status']}），不重复生成。"
        if not self.cfg.vault or not pb["path"]:
            return "读不到 Playbook 原文：未配置 PA_VAULT 或 Playbook 没有路径。"
        path = Path(self.cfg.vault) / pb["path"]
        if not path.is_file():
            return f"Playbook 文件不存在：{pb['path']}"

        catalog = {name: tool.description for name, tool in self.tools.items()}
        try:
            draft = await draft_skill_from_playbook(
                self.memory.llm, playbook_title=pb["title"],
                playbook_text=path.read_text(encoding="utf-8", errors="replace"), tool_catalog=catalog,
            )
            res = propose_skill_from_playbook(
                store, self.clock, self.cfg.home, playbook_id=playbook_id,
                name=draft["name"] or playbook_id, description=draft["description"], tools=draft["tools"],
                stop=draft["stop"], steps_md=draft["steps_md"], valid_tool_names=set(self.tools),
            )
        except ValueError as e:
            return f"生成 Skill 失败：{e}"
        except Exception as e:  # 模型返回了非法 JSON 等：告诉用户，不影响主流程
            log.exception("skill propose failed")
            return f"生成 Skill 失败：{type(e).__name__}: {e}"

        if channel and channel in self.channels and hasattr(self.channels[channel], "send_card"):
            await self._emit_card(self.channels[channel], res["card"], f"审批新 Skill：{res['name']}")
        skill_md = Path(res["path"]).read_text(encoding="utf-8")
        note = f"\n（起草时剔除了未注册的工具：{draft['rejected_tools']}）" if draft["rejected_tools"] else ""
        return (f"已生成 Skill 提议「{res['name']}」（待审批，审批前不会出现在 system prompt 里，也不能 skill_load）。{note}\n\n"
                f"{skill_md}\n发送 `/skill approve {res['name']}` 启用，或 `/skill discard {res['name']}` 放弃。")

    def _vault_command(self, arg: str) -> str:
        if not self.cfg.vault:
            return "未配置 PA_VAULT。"
        sub = arg.strip().lower()
        if sub == "moc":
            res = rebuild_mocs(self.cfg.vault, self.memory.store, self.clock)
            return f"MOC 重建完成：{len(res)} 个主题。"
        if sub == "color":
            res = update_obsidian_graph_colors(self.cfg.vault, self.memory.store, self.clock)
            return f"Obsidian 着色已更新：{res['counts']}"
        stats = scan_vault(self.cfg.vault, self.memory.store, self.clock)
        return f"Vault 扫描完成：{stats}"

    async def memory_command(self, arg: str) -> str:
        sub, _, rest = arg.partition(" ")
        store = self.memory.store
        if sub == "search" and rest:
            from .memory.retrieve import render_hits
            hits = await self.memory.retriever.search(rest, k=10, include_expired=True, touch=False, log=False)
            return render_hits(hits) or "没有找到。"
        if sub == "forget" and re.fullmatch(r"[fer]?\d+", rest):
            store.forget(int(rest.lstrip("fer")))
            return f"已彻底删除记忆 {rest}。"
        if sub in ("off", "on"):
            store.kv_set("recall_enabled", sub == "on")
            return ("已开启记忆召回。" if sub == "on" else
                    "已关闭记忆召回：之后的对话只注入当前时间，memory_search 也不可用；"
                    "核心记忆和后台记忆写入照常（要停写入请 /memory disable 或 forget）。发 /memory on 恢复。")
        if sub in ("disable", "enable") and re.fullmatch(r"[fer]?\d+", rest):
            mem_id = int(rest.lstrip("fer"))
            ok = store.disable(mem_id) if sub == "disable" else store.enable(mem_id)
            if ok and sub == "enable":
                from .memory import denials
                denials.retract(store, mem_id)      # 恢复被否认的推断 = 改主意了，否认一起撤掉
            if ok:
                return f"已{'停用' if sub == 'disable' else '恢复'}记忆 {rest}（可以用 /memory {'enable' if sub == 'disable' else 'disable'} {rest} 撤回）。"
            return (f"记忆 {rest} 不存在或已经失效。" if sub == "disable" else
                    f"记忆 {rest} 不存在、仍在生效、已被新版本取代或已彻底删除，无法恢复。")
        if sub == "deny" and re.fullmatch(r"[fer]?\d+", rest.strip()):
            from .memory import denials
            try:
                d = await denials.deny(store, self.memory.embedder, int(rest.strip().lstrip("fer")))
            except ValueError as e:
                return str(e)
            return (f"已否认这条推断并停用：{d['text']}\n之后换个说法推出类似的结论也会被挡掉"
                    f"（改主意了发 /memory enable {rest.strip()}）。")
        if sub == "edit":
            return await self._memory_edit(rest)
        if sub == "space":
            m = re.fullmatch(r"([fer]?\d+)\s+(\S+)", rest.strip())
            target = normalize(m.group(2), allow_global=True) if m else None
            if not target:
                return "用法：/memory space <id> 学习|生活|通用"
            if not store.set_space(int(m.group(1).lstrip("fer")), target):
                return f"记忆 {m.group(1)} 不存在。"
            return f"已把记忆 {m.group(1)} 移到{SPACE_LABEL[target]}，下一句话起就按新的分类想起它。"
        if sub == "export":
            from .memory.export import export_memories
            try:
                paths = export_memories(store, self.cfg.home / "exports", fmt=rest.strip() or "md", clock=self.clock)
            except ValueError as e:
                return str(e)
            return "已按空间导出：\n" + "\n".join(f"- {p}" for p in paths)
        facts = store.select(("fact",), limit=15)
        lines = [f"- f{m['id']} {m['text']}" for m in facts]
        state = "" if self.memory.recall_enabled else "【记忆召回已关闭，/memory on 恢复】\n"
        usage = ("\n\n用法：/memory search 词 | off | on | disable id | enable id | deny id（否认推断）| edit id 新文本 | "
                 "space id 学习|生活|通用 | export [md|json] | forget id（彻底删除）")
        return state + self.memory.core_prompt() + "\n\n最近的事实：\n" + ("\n".join(lines) or "（无）") + usage

    async def _memory_edit(self, rest: str) -> str:
        """/memory edit：用户亲手改写一条记忆，走 supersede（旧版本留着、可追溯），事件记 EDIT。"""
        m = re.fullmatch(r"([fer]?\d+)\s+(.+)", rest.strip(), flags=re.S)
        if not m:
            return "用法：/memory edit <id> <新文本>"
        store = self.memory.store
        old = store.get(int(m.group(1).lstrip("fer")))
        if old is None or old["valid_to"] is not None:
            return f"记忆 {m.group(1)} 不存在或已经失效，只能改当前生效的记忆。"
        text = m.group(2).strip()
        vec = (await self.memory.embedder.embed([text]))[0]
        try:
            new_id = store.supersede(old["id"], text, importance=old["importance"], vec=vec,
                                     source={"origin": "owner", "via": "memory_edit"}, actor="user",
                                     reason="用户手动编辑", op="EDIT")
        except ValueError as e:
            return str(e)
        return f"已更新：{old['kind'][0]}{old['id']} → {old['kind'][0]}{new_id}（旧版本保留在历史里）。"

    def context_report(self) -> str:
        """Letta 的 context window viewer：按段统计这次请求的 token 估算。"""
        agent = self.main_agent()
        prompt = agent.system_prompt
        core = self.memory.core_prompt()
        schemas = [t.schema() for t in agent.tools.values()]
        msgs = agent.session.messages()
        parts = {"system（不含核心记忆）": estimate_tokens([{"c": prompt.replace(core, "")}]),
                 "核心记忆": estimate_tokens([{"c": core}]), "工具定义": estimate_tokens(schemas),
                 f"历史消息（{len(msgs)} 条）": estimate_tokens(msgs)}
        total = sum(parts.values())
        lines = [f"- {k}: ~{v}" for k, v in parts.items()]
        return "\n".join(lines + [f"合计 ~{total} / {agent.llm.context_window} tokens（粗估）"])

    # ---------------- 定时任务、早晚报与卡片回调 ----------------
    def on_card_action(self, value: dict):
        """处理飞书卡片按钮回调（在事件循环里执行，不阻塞 3 秒窗口）。"""
        kind = value.get("kind")
        with self.tracer.span("card", str(kind or "unknown"), attrs={"action": value.get("action")}):
            if kind == "brief_feedback":
                item_id = int(value["item_id"])
                action = str(value["action"])
                res = self.memory.store.record_feedback(item_id, action)
                if action == "deep_read":
                    item = self.memory.store.get_item(item_id)
                    if item:
                        self._spawn(self._run_deep_read(item), name=f"deep_read:{item_id}")
                return res
            if kind == "vault_preview":
                pid = str(value.get("preview_id") or "")
                action = str(value.get("action") or "discard")
                ptype = value.get("preview_type")
                if ptype == "skill":
                    if action == "accept":
                        return approve_skill(self.memory.store, self.clock, pid)
                    return disable_skill(self.memory.store, pid)
                draft = self.memory.store.kv_get(f"vault_preview:{pid}")
                if not draft:
                    return None
                if action != "accept":
                    return {"discarded": discard_preview(self.memory.store, pid)}
                if not self.cfg.vault:
                    return {"written": False, "reason": "no_vault"}
                if draft.get("preview_type") == "playbook":
                    return commit_playbook_preview(self.cfg.vault, self.memory.store, self.clock, pid)
                return commit_spot_preview(self.cfg.vault, self.memory.store, self.clock, pid)
            if kind == "config_undo":
                key = str(value.get("key") or "")
                if key not in BY_KEY or BY_KEY[key].restart:
                    return None
                if (self.settings.environ.get(key) or BY_KEY[key].default or "") != (value.get("new") or ""):
                    return {"undone": False, "label": BY_KEY[key].label}      # 之后又改过：不拿旧值覆盖新改动
                self.settings.update({key: str(value.get("old") or "")})
                self.apply_settings([key])
                return {"undone": True, "label": BY_KEY[key].label, "value": _shown(key, value.get("old") or "")}
            if kind == "suggestion":
                key, command = str(value.get("key") or ""), str(value.get("command") or "")
                if value.get("action") != "accept":
                    suggest_mod.snooze(self.memory.store, self.clock, key)
                    return {"suggestion": "dismissed"}
                if not command.startswith(suggest_mod.ALLOWED_PREFIXES):   # 按钮只能触发这三种命令
                    return None
                target = value.get("channel") if value.get("channel") in self.channels else next(iter(self.channels))
                self.submit(Inbound(target, command))
                return {"suggestion": "accepted", "command": command}
            if kind == "path_preview":
                pid = str(value.get("preview_id") or "")
                if value.get("action") in ("accept", "accept_plain"):
                    try:
                        return self._commit_path(pid, with_goal=value["action"] == "accept")
                    except ValueError as e:
                        return {"reason": str(e)}
                return {"discarded": paths_mod.discard_path(self.memory.store, pid)}
            if kind in ("goal_preview", "decision_preview"):
                mod = goals_mod if kind == "goal_preview" else decisions_mod
                pid = str(value.get("preview_id") or "")
                if value.get("action") == "accept":
                    try:
                        if kind == "goal_preview":
                            return self._commit_goal(pid)
                        return mod.commit(self.memory.store, self.clock, pid, value.get("followed"))
                    except ValueError:
                        return None
                return {"discarded": mod.discard(self.memory.store, pid)}
            if kind == "judgment_mark":
                try:
                    res = record_mod.mark(self.memory.store, self.clock, value.get("prediction_id"), value.get("action"))
                    return {"text": record_mod.marked_text(res), "tell": res["tightened"]}
                except ToolError as e:
                    return {"text": str(e), "tell": True}
            if kind == "judgment_preview":
                pid = str(value.get("preview_id") or "")
                if value.get("action") == "accept":
                    return self._start_judgment(pid)
                return {"discarded": judgments_mod.discard(self.memory.store, pid)}
            if kind == "trip_preview":
                pid = str(value.get("preview_id") or "")
                if value.get("action") == "accept":
                    try:
                        return trips_mod.commit_preview(self.memory.store, self.clock, self.cfg.home, pid)
                    except ValueError:
                        return None
                return {"discarded": trips_mod.discard_preview(self.memory.store, pid)}
            if kind == "dream_proposal":
                pid = str(value.get("proposal_id") or "") or None
                action = str(value.get("action") or "discard")
                if action == "accept":
                    return apply_dream_proposal(self.memory.store, self.clock, pid)
                return {"discarded": discard_dream_proposal(self.memory.store, pid)}
            return None

    async def _run_deep_read(self, item: dict):
        from .daily.quarantine import quarantine_deep_read
        q = item.get("quarantined_json") or {}
        body = q.get("summary") if isinstance(q, dict) else ""
        try:
            await quarantine_deep_read(
                self.quarantine_llm,
                arxiv_id=item.get("ext_id") or str(item["id"]),
                title=item.get("title") or "",
                abstract_or_body=body or item.get("title") or "",
                url=item.get("url") or "",
                vault_root=self.cfg.vault,
                store=self.memory.store,
                item_id=item["id"],
                read_on=self.clock.now().strftime("%Y-%m-%d"),
            )
        except Exception:
            log.exception("deep_read failed for item %s", item.get("id"))

    async def _fetch_daily_inputs(self) -> tuple[list[dict] | None, dict | None]:
        if self.daily_fetcher is None:
            return None, None
        res = self.daily_fetcher(self.cfg, self.clock)
        res = await res if inspect.isawaitable(res) else res
        if isinstance(res, dict):
            return res.get("raw_items"), res.get("cal_info")
        return res, None

    async def run_morning_brief(self, *, deliver: bool = True) -> dict | None:
        from .daily.brief import build_morning_brief
        with self.tracer.span("brief", "morning", attrs={"deliver": deliver}):
            today = self.clock.now().strftime("%Y-%m-%d")
            if deliver and self.memory.store.get_brief(today, "morning") is not None:
                return None
            raw_items, cal_info = await self._fetch_daily_inputs()
            goal_secs = research_mod.brief_sections(self.memory.store)   # D73：置顶告警 + 还没进过早报的周报
            brief = await build_morning_brief(
                self.cfg, self.memory.store, self.llm, self.quarantine_llm, self.clock,
                raw_items=raw_items, cal_info=cal_info, embedder=self.memory.embedder,
                goal_alerts=goal_secs["alerts"], goal_digests=goal_secs["digests"],
            )
            if deliver:
                sent = await self.deliver_fixed_brief(
                    "morning", brief["text"], {"items": brief["items"], "plan": brief["plan"]},
                    card=brief["card"], date_str=brief["date"],
                )
                if sent:
                    research_mod.mark_briefed(self.memory.store, self.clock, goal_secs)
                    await self.report_missed_reminders()
                return brief if sent else None
            return brief

    async def run_evening_checkin(self, *, deliver: bool = True) -> dict | None:
        from .daily.checkin import compose_evening_checkin
        with self.tracer.span("brief", "evening", attrs={"deliver": deliver}):
            today = self.clock.now().strftime("%Y-%m-%d")
            if deliver and self.memory.store.get_brief(today, "evening") is not None:
                return None
            checkin = await compose_evening_checkin(self.memory.store, self.llm, self.clock)
            if deliver:
                items = checkin["judgments"]
                sent = await self.deliver_fixed_brief(
                    "evening", checkin["text"], checkin["items"], date_str=checkin["date"],
                    card=record_mod.evening_card(checkin["text"], items) if "feishu" in self.channels else None,
                )
                if sent:
                    record_mod.mark_asked(self.memory.store, items)
                return checkin if sent else None
            return checkin

    async def _startup_catch_up(self):
        try:
            self.resume_judgments()
        except Exception:
            log.exception("接着跑上次没完成的判断失败")
        try:
            await self.catch_up_briefs()
        except Exception:
            log.exception("catch_up_briefs failed on startup")
        try:   # 周一凌晨电脑没开也不丢快照：上一周的文件不存在就补写
            self.write_metrics_snapshot()
        except Exception:
            log.exception("metrics snapshot failed on startup")
        try:   # 周日夜里电脑没开：开机补跑上一轮（每个目标每周只补一次）
            if research_mod.due_for_weekly(self.memory.store, self.clock):
                await self.run_goal_tracking("catch_up")
        except Exception:
            log.exception("goal tracking catch-up failed on startup")
        if self.venue_pool_factory is not None and self.memory.store.kv_get("venue_pool_initialized_at") is None:
            self.start_venue_refresh()      # 第一次建池要几分钟到半小时，放后台，不挡开机补发

    def start_venue_refresh(self, *, force: bool = False) -> bool:
        """后台刷新顶会论文池；已经在刷就不重复开。返回这次有没有新开。"""
        if self._venue_refresh is not None and not self._venue_refresh.done():
            return False
        self._venue_refresh = asyncio.create_task(self.refresh_venues(force=force), name="venue-refresh")
        self.background.add(self._venue_refresh)
        self._venue_refresh.add_done_callback(self.background.discard)
        return True

    async def refresh_venues(self, *, force: bool = False) -> dict | None:
        from .daily.sources import load_sources_config
        src = load_sources_config(self.cfg.home, getattr(self.cfg, "modules", None))
        if self.venue_pool_factory is None or not src["venues_enabled"]:
            return None
        try:
            with self.tracer.span("venues", "refresh", attrs={"force": force}):
                res = await self.venue_pool_factory(self.memory.store, self.clock).refresh(src["keywords"], force=force)
        except Exception:
            log.exception("venue pool refresh failed")
            return None
        ok = sum(1 for e in res["editions"] if e["status"] == "ok")
        added = sum(e["added"] for e in res["editions"])
        log.info("venue pool refresh: %d editions ok, %d papers added, pool %d", ok, added, res["pool"])
        return res

    async def catch_up_briefs(self) -> list[str]:
        """开机补发：仅检查今天已过预定时间且尚未发过的早报/晚间打卡，绝不补历史日期。"""
        now = self.clock.now()
        today = now.strftime("%Y-%m-%d")
        hhmm = now.strftime("%H:%M")
        sent: list[str] = []
        if hhmm >= self.cfg.morning_brief_at and self.memory.store.get_brief(today, "morning") is None:
            if await self.run_morning_brief(deliver=True):
                sent.append("morning")
        if hhmm >= self.cfg.evening_checkin_at and self.memory.store.get_brief(today, "evening") is None:
            if await self.run_evening_checkin(deliver=True):
                sent.append("evening")
        return sent

    def _junk_deadline(self, r: dict) -> bool:
        """邮件来的截止日按原邮件标题和分读分类判断（D62）；找不到原邮件（旧数据 / 手动加的）才看提醒文字。"""
        origin = str(r.get("origin") or "")
        if origin.startswith("mail:") and origin[5:].isdigit():
            item = self.memory.store.get_item(int(origin[5:]))
            if item is not None:
                q = item.get("quarantined_json") or {}
                return blocks_deadline(item["title"], q.get("category", "") if isinstance(q, dict) else "")
        return is_promotional(r["text"])

    async def check_urgent_deadlines(self) -> int:
        """检查 24 小时内到期的未处理截止日，占用第 3 条主动消息配额推送一次。"""
        store = self.memory.store
        now = self.clock.time()
        cutoff = now + 24 * 3600
        candidates: list[tuple[str, str, str]] = []   # (来源, 消息, 发出后要置位的 kv)
        for r in store.list_reminders(status="open"):
            due = float(r["due_at"])
            if now <= due <= cutoff:
                kv_key = f"alerted_reminder:{r['id']}"
                if store.kv_get(kv_key):
                    continue
                if self._junk_deadline(r):   # 推销 / 续费 / 钓鱼邮件不算紧急截止（D56 ⑤ / D62）
                    store.update_reminder_status(r["id"], "ignored")
                    log.info("截止日候选 %s 像推销邮件，已忽略：%s", r["id"], r["text"][:60])
                    continue
                candidates.append(("deadline", f"⏰ 24小时内截止提醒：{r['text']}（截止 {fmt_time(due)}）", kv_key))
        # 临时加的行程：出发不到 24 小时、早报没来得及提（D38 / D43）
        for t in trips_mod.due_departures(store, self.clock):
            candidates.append(("trip", f"🧳 出发提醒：{t['goal']}，{fmt_time(t['deadline'])} 出发。"
                               f"草稿见 `/trip show {t['id']}`（车次等未核实，出发前确认）", f"trip_alerted:{t['id']}"))
        # D73 ⑧：目标告警也排进第 3 条配额，排在截止日和出发之后；没抢到的留着，第二天早报置顶
        for a in research_mod.pending_alerts(store)[:1]:
            candidates.append(("goal-alert", a["text"], f"goal_alert:{a['id']}"))
        if not candidates:
            return 0
        now_dt = self.clock.now()
        reason = self._proactive_block_reason(now_dt, urgent_deadline=True)
        if reason:   # 配额当天不会再空出来：每天只记一条，不再每小时刷三条一样的 WARNING
            day_key = f"urgent_blocked:{now_dt:%Y-%m-%d}"
            if not store.kv_get(day_key):
                store.kv_set(day_key, True)
                log.warning("紧急提醒今天不再尝试（%d 条候选）：%s", len(candidates), reason)
            return 0
        sent = 0
        for source, msg, kv_key in candidates:
            if source == "goal-alert" and sent:
                break                       # 截止日已经用掉了第 3 条，告警顺延
            if await self.deliver_proactive(msg, source, urgent_deadline=True):
                if source == "goal-alert":
                    research_mod.mark_alerts(store, self.clock, [int(kv_key.split(":")[1])], "sent")
                else:
                    store.kv_set(kv_key, True)
                sent += 1
        return sent

    async def deliver_fixed_brief(self, kind: str, text: str, items, *, card: dict | None = None,
                                  date_str: str | None = None) -> bool:
        """发送固定两条（早报 / 晚间打卡）：先落库 briefs 占位防重发，不受 08:00 静默窗口拦截。

        发送失败时要撤掉占位：否则这一天这条固定消息被当成「已发」，补发和重试都不会再来。
        """
        now = self.clock.now()
        today = date_str or now.strftime("%Y-%m-%d")
        if self.memory.store.get_brief(today, kind) is not None:
            return False
        self.memory.store.save_brief(today, kind, items, text, sent_at=now.timestamp())
        channel = self.channels.get("feishu") or next(iter(self.channels.values()))
        try:
            if card is not None and hasattr(channel, "send_card"):
                await channel.send_card(card, text_fallback=text)
            else:
                await channel.send(text)
        except Exception:
            self.memory.store.delete_brief(today, kind)
            log.exception("固定消息发送失败（%s %s，渠道 %s）：已撤掉 briefs 占位，下次 tick / 重启会重试",
                          today, kind, getattr(channel, "name", "?"))
            return False
        key = f"proactive:{today}"
        self.memory.store.kv_set(key, self.memory.store.kv_get(key, 0) + 1)
        await self._mirror_proactive(text, kind, channel)
        self.pending_notes.append(f"[主动消息 · {kind} · {fmt_time(now)}] {text}")
        self._flush_notes()
        log.info("固定消息已发送（%s %s）：%s", today, kind, text[:120].replace("\n", " "))
        return True

    def write_metrics_snapshot(self):
        """每周快照（D46）：上一个完整 ISO 周写一份，已有就跳过。只读数据库，不发消息。"""
        from .metrics import write_weekly_snapshot
        path = write_weekly_snapshot(self.memory.store.db, self.cfg.home / "metrics", self.clock.now())
        if path:
            log.info("每周指标快照已写入 %s", path)
        return path

    async def run_vault_nightly(self) -> dict:
        if not self.cfg.vault:
            return {"skipped": True}
        scan_stats = scan_vault(self.cfg.vault, self.memory.store, self.clock)
        mocs = rebuild_mocs(self.cfg.vault, self.memory.store, self.clock)
        colors = update_obsidian_graph_colors(self.cfg.vault, self.memory.store, self.clock)
        return {"scan": scan_stats, "mocs": len(mocs), "colors": colors}

    async def on_due(self, job: Job):
        self._spawn(self._run_job_logged(job), name=f"job:{job.id}")

    async def _run_job_logged(self, job: Job):
        """跑任务并兜住所有异常：spawn 出去的任务异常没人 await，会被事件循环当垃圾扔掉、只在进程退出时才提示。"""
        with self.tracer.span("cron", job.name, attrs={"job_id": job.id, "handler": job.handler}) as sp:
            try:
                await self._run_job(job, sp)
            except Exception as e:
                sp.set_status("error", f"{type(e).__name__}: {e}")
                log.exception("定时任务 %s（%s）执行异常", job.name, job.id)

    def _cron_session(self, job: Job) -> Session:
        path = self.cfg.home / "cron" / f"{job.id}.jsonl"
        # heartbeat 每 30 分钟追加一轮；长期运行会无限膨胀并触发反复 compaction 与超时，超 128KB 时轮转
        if job.id == "heartbeat" and path.is_file() and path.stat().st_size >= 128 * 1024:
            backup = path.with_name(path.name + ".old")
            if backup.exists():
                backup.unlink()
            path.replace(backup)
            log.info("heartbeat 会话日志超过 128KB，已轮转为 %s", backup.name)
        return Session(path, clock=self.clock.time)

    async def _run_job(self, job: Job, sp=None):
        if job.handler == "maintenance":
            if self.main is not None and not self.busy() and self.needs_reset(self.main.session):
                self.rotate("nightly")
            await self.memory.spawn(self.memory.nightly(), "nightly")
            return
        if job.handler == "vault_nightly":
            await self.run_vault_nightly()
            return
        if job.handler == "morning_brief":
            await self.run_morning_brief(deliver=True)
            return
        if job.handler == "metrics_weekly":
            self.write_metrics_snapshot()
            return
        if job.handler == "urgent":
            await self.check_urgent_deadlines()
            return
        if job.handler == "venue_refresh":
            await self.refresh_venues()
            return
        if job.handler == "goal_weekly":
            from .learning import run_weekly as learning_weekly
            learning_weekly(self.memory.store, self.clock)       # D73 ⑫：学习目标的每周检查，不调模型
            await self.run_goal_tracking("weekly")
            return
        if job.handler == "evening_checkin":
            await self.run_evening_checkin(deliver=True)
            return
        if job.handler == "reminder":   # 用户提醒：代码原样发送，不调模型（D56）
            await self._deliver_user_job(job, f"⏰ 提醒：{job.prompt}")
            return
        user_job = not job.builtin
        rid = self.reminders.begin(job, self.clock.time()) if user_job else None
        scratch = Path(job.scratch).read_text(encoding="utf-8") if job.scratch and Path(job.scratch).is_file() else ""
        session = self._cron_session(job)
        agent = Agent(self.llm, self.tools, session, self.system_prompt(proactive=True), max_steps=12, name=f"cron:{job.id}")
        agent.on("before_run", self.memory.recall)   # 能读记忆；没有 run_end 钩子：定时任务的输出不产生记忆
        agent.on("before_tool", self.approvals.hook(agent, self._policy("suggest"), lambda: None))
        agent.on("event", self.tracer.agent_event_hook())
        start = len(session.events)
        if sp is not None:
            sp.set_attr("session", self._rel_home(session.path))
        prompt = (f"{job.prompt}\n\n<scratch>\n{scratch or '（无）'}\n</scratch>\n"
                  f"<last_result>\n{job.last_result or '（无）'}\n</last_result>")
        try:
            out = (await agent.run(prompt, from_user=False)).strip()
        except Exception as e:
            log.exception("job %s failed", job.id)
            if not user_job:
                return
            # 用户定的任务不能因为模型欠费 / 出错就消失：退回发送任务原文（D56 ②）
            out = (f"⏰ {job.name}\n（定时任务的模型调用失败：{type(e).__name__}，下面是任务原文）\n{job.prompt[:800]}")
        finally:
            if sp is not None:
                sp.set_attr("events", [start, len(session.events)])
        if not out or out == "NO_REPLY" or out.endswith("\nNO_REPLY"):
            log.info("定时任务 %s（%s）没有值得说的事（NO_REPLY）", job.name, job.id)
            if user_job:
                self.reminders.finish(rid, job, "skipped")
            return
        job.last_result = f"{fmt_time(self.clock.now())}: {out[:500]}"
        if user_job:
            await self._deliver_user_job(job, out, rid=rid)
        else:
            sent = await self.deliver_proactive(out, job.name)
            log.info("定时任务 %s（%s）%s", job.name, job.id,
                     "已推送" if sent else "有输出但未推送（原因见上一条 WARNING）")
        self.scheduler.save()   # last_result 落盘：下次运行靠它避免重复提醒，也是这次的落地证据

    # ---------------- 用户提醒（D56） ----------------
    USER_RETRY_DELAYS = (60, 180, 360)   # 失败后 10 分钟内再试 3 次

    async def deliver_user(self, text: str, source: str) -> tuple[bool, str]:
        """用户要求的提醒：不看安静时段、不占主动消息配额（不变量 5）。返回 (是否发出, 失败原因)。"""
        channel = self.channels.get("feishu") or next(iter(self.channels.values()))
        try:
            await (channel.send(text, source) if getattr(channel, "labels_source", False) else channel.send(text))
        except Exception as e:
            log.exception("用户提醒发送失败（%s，渠道 %s）", source, getattr(channel, "name", "?"))
            return False, f"{type(e).__name__}: {e}"[:200]
        await self._mirror_proactive(text, source, channel)
        self.pending_notes.append(f"[提醒 · {source} · {fmt_time(self.clock.now())}] {text}")
        self._flush_notes()
        log.info("用户提醒已发送（%s，渠道 %s，不占配额）：%s", source, getattr(channel, "name", "?"),
                 text[:120].replace("\n", " "))
        return True, ""

    async def _deliver_user_job(self, job: Job, text: str, *, rid: int | None = None) -> bool:
        if rid is None:
            rid = self.reminders.begin(job, self.clock.time())
        ok, err = await self.deliver_user(text, job.name)
        if ok:
            self.reminders.finish(rid, job, "sent", attempts=1, text=text[:500])
            return True
        self._spawn(self._retry_user_job(job, text, rid, err), name=f"retry:{job.id}")
        return False

    async def _retry_user_job(self, job: Job, text: str, rid: int | None, err: str):
        attempts = 1
        for delay in self.USER_RETRY_DELAYS:
            await self.clock.sleep(delay)
            attempts += 1
            ok, err = await self.deliver_user(text, job.name)
            if ok:
                self.reminders.finish(rid, job, "sent", attempts=attempts, text=text[:500])
                return
        self.reminders.finish(rid, job, "failed", attempts=attempts, error=err, text=text[:500])
        # 用户下一次说话时模型能看到；明早早报后再单独补报一次
        self.pending_notes.append(f"[错过的提醒 · {job.name} · {fmt_time(self.clock.now())}] "
                                  f"重试 {attempts} 次仍没发出去（{err}）。原文：{text}")
        self._flush_notes()
        log.error("用户提醒 %s（%s）重试 %d 次仍失败：%s", job.name, job.id, attempts, err)

    async def report_missed_reminders(self) -> int:
        rows = self.memory.store.reminder_unreported_failures() if hasattr(self.memory.store, "reminder_rows") else []
        if not rows:
            return 0
        lines = [f"- {r['name']}（原定 {fmt_time(r['due_at']) if r['due_at'] else '—'}）：{(r['text'] or '')[:200]}"
                 for r in rows]
        ok, _ = await self.deliver_user("📭 这些提醒之前没发出去：\n" + "\n".join(lines), "missed-reminders")
        if ok:
            self.memory.store.reminder_mark_reported([r["id"] for r in rows])
        return len(rows) if ok else 0

    def _proactive_block_reason(self, now, *, urgent_deadline: bool = False) -> str:
        """系统发起的主动消息为什么不能发；空串表示可以发。用户要求的提醒不走这里（D56）。"""
        if in_window(now, *self.cfg.quiet_hours):
            return "处在安静时段 %s–%s" % tuple(self.cfg.quiet_hours)
        today = now.strftime("%Y-%m-%d")
        count = self.memory.store.kv_get(f"proactive:{today}", 0)
        cap = self.cfg.proactive_daily_cap
        if count >= cap:
            return f"今天已发 {count} 条，达到上限 {cap}"
        fixed_sent = self.memory.store.db.execute("SELECT COUNT(*) FROM briefs WHERE date = ?", (today,)).fetchone()[0]
        if fixed_sent > 0:
            if not urgent_deadline:
                return f"今天已发固定消息 {fixed_sent} 条，只有截止日、出发提醒和目标告警能占用第 3 条配额"
            reserved_fixed = max(0, 2 - fixed_sent)
            if count + reserved_fixed >= cap:
                return f"第 3 条配额已用完（今天已发 {count} 条，还要给固定消息留 {reserved_fixed} 个位置）"
        return ""

    async def deliver_proactive(self, text: str, source: str, *, urgent_deadline: bool = False) -> bool:
        """系统发起的主动消息（heartbeat、截止日、出发提醒）：安静时段不发；第 3 条配额只留给 24 小时内的截止日和出发。

        用户要求的提醒走 deliver_user，不受这些限制（D56：12-09 11:30 的提醒就是被这里的配额吞掉的）。
        每一条「不发」都必须留 WARNING：这里过去对这种情况直接 return False，2026-11-30 20:30 的清库
        提醒就是这样无声消失的——cron 隔离会话里有完整输出，用户侧什么都没收到，日志里也没有任何记录。
        """
        now = self.clock.now()
        reason = self._proactive_block_reason(now, urgent_deadline=urgent_deadline)
        if reason:
            log.warning("主动消息未发送（%s）：%s", source, reason)
            return False
        key = f"proactive:{now:%Y-%m-%d}"
        count = self.memory.store.kv_get(key, 0)
        channel = self.channels.get("feishu") or next(iter(self.channels.values()))
        try:
            await channel.send(text)
        except Exception:
            # 不吞：日志写清原因和原文，计数器不增加（否则会被当成「已发」而永久丢掉）；不做自动重试
            log.exception("主动消息发送失败（%s，渠道 %s）：未计入今日配额，需要手动重发。内容：%s",
                          source, getattr(channel, "name", "?"), text)
            return False
        self.memory.store.kv_set(key, count + 1)
        await self._mirror_proactive(text, source, channel)
        self.pending_notes.append(f"[主动消息 · {source} · {fmt_time(now)}] {text}")
        self._flush_notes()
        log.info("主动消息已发送（%s，今天第 %d 条，渠道 %s）：%s", source, count + 1,
                 getattr(channel, "name", "?"), text[:120].replace("\n", " "))
        return True