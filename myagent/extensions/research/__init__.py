"""科研跟踪扩展（D73 ②，D83 从网关搬出来；对照课题是 D94 ②）：科研目标这一种模板，每周一轮的跟踪和告警，读完论文后的对照。

目标的草稿、确认、暂停、档位、周报进早报都归底座（goals.py）。card.py 是研究卡片和文献对照表两个文件，interview.py 用访谈把卡片填上，
tracking.py 是一轮跟踪怎么跑，fit.py 是精读一篇之后和课题的对照（论文扩展读完了发 paper_read，两边互不依赖）。
"""
import logging
from functools import partial

from ...personal import goals
from ...personal.daily.arxiv import fetch_arxiv_window
from ...personal.ext import Action, Section, ToolError, params
from . import tracking
from .fit import Fits
from .interview import Interview

log = logging.getLogger("myagent.research")


def register(orbit):
    r = Research(orbit)
    orbit.goal_template("research", tracking.TEMPLATE, run=r.start)
    for action in tracking.make_actions(orbit.store, orbit.clock, orbit.cfg.vault):
        orbit.action(action)
    day, hour, minute = tracking.WEEKLY_AT      # 周日夜里跑（安静时段），告警顺延进周一早报
    orbit.job("goal-weekly", lambda: r.track("weekly"), kind="weekly", at=f"{hour:02d}:{minute:02d}", days=[day])
    orbit.on("startup", r.catch_up)
    orbit.on("morning", r.alerts, order=10)
    orbit.on("urgent", r.urgent, order=1000)        # 排在截止日和出发之后
    talk, fits = Interview(orbit), Fits(orbit)
    for action in (*talk.actions(), *fit_actions(fits)):
        orbit.action(action)
    orbit.command("/课题", talk.command)
    orbit.card("research_card", talk.on_card)
    orbit.on("occupied", lambda: {"what": "聊研究卡片", "cancel": "/课题 cancel"} if talk.active() else None)
    orbit.on("paper_read", fits.on_read)
    orbit.request(("research_fit",), lambda msg: fits.view(str(msg.get("key"))))

    async def adopt(msg: dict) -> dict:             # 论文页上的“采纳 / 撤回”：和敲命令走同一个 Action
        return {"text": await orbit.call(msg["type"], ref=str(msg.get("ref")))}
    orbit.request(("research_adopt", "research_unadopt"), adopt)


def fit_actions(fits: Fits) -> list[Action]:
    """只有用户能采纳：研究计划里写什么由他定，模型没有这个工具。"""
    def ref(*verbs):
        def parse(arg: str) -> dict | None:
            w = arg.split()
            if not w or w[0] not in verbs:
                return None
            if len(w) != 2:
                raise ToolError(f"用法：/课题 {verbs[0]} <编号>，编号在论文页上")
            return {"ref": w[1]}
        return parse
    return [Action("research_adopt", "把论文里能借的一条写进研究卡片的实验设计。", fits.adopt, params(["ref"], ref="string"), "/课题", ref("采纳"), nl=False),
            Action("research_unadopt", "把采纳过的一条从研究卡片里拿掉。", fits.unadopt, params(["ref"], ref="string"), "/课题", ref("撤回"), nl=False)]


class Research:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock = orbit, orbit.store, orbit.clock
        self.task = None                     # 用户要求的那一轮，同时只跑一轮

    def start(self, goal: dict) -> str:
        """/目标 run：用户要求的立即跑一轮。后台跑（要几十秒），结果按用户提醒发（不占主动消息配额）。"""
        if self.task is not None and not self.task.done():
            return "已经有一轮跟踪在跑了，跑完会把结果发给你。"
        self.task = self.orbit.spawn(self.track("manual", goal_ids=[goal["id"]]), name="goal-run")
        return (f"开始跑「{goal['goal']}」的一轮跟踪（顶会池 + arXiv，最多细看 {goal['constraints'].get('max_per_run', 15)} 篇），"
                "跑完把结果发给你。")

    async def catch_up(self):
        """周日夜里电脑没开：开机补跑上一轮（每个目标每周只补一次）。"""
        if tracking.due_for_weekly(self.store, self.clock):
            await self.track("catch_up")

    async def track(self, trigger: str, *, goal_ids=None) -> list[dict]:
        """逐个跑进行中的科研目标。每个目标一个 trace，方便按 trace 记成本；单个目标失败不影响别的。"""
        orbit, store = self.orbit, self.store
        arxiv = orbit.opts.get("arxiv") or (fetch_arxiv_window if orbit.online and orbit.switch("papers") else None)     # 论文关了就不查 arXiv
        todo = [g for g in goals.live_goals(store, "research") if g["status"] == "active" and (goal_ids is None or g["id"] in goal_ids)]
        if trigger == "catch_up":
            due = {g["id"] for g in tracking.due_for_weekly(store, self.clock)}
            todo = [g for g in todo if g["id"] in due]
        results = []
        for i, g in enumerate(todo):
            if i and arxiv is not None:
                await self.clock.sleep(3)          # arXiv API 要求请求之间至少隔 3 秒
            tid = orbit.tracer.new_trace_id()
            try:
                with orbit.tracer.span("goal", g["id"], trace_id=tid, attrs={"trigger": trigger}):
                    res = await tracking.run_goal(
                        store, self.clock, orbit.quarantine_llm, g, vault=orbit.cfg.vault, embedder=orbit.memory.embedder,
                        arxiv_fetch=arxiv, permission=orbit.permission(), trigger=trigger, trace_id=tid, sleep=self.clock.sleep)
            except Exception as e:
                log.exception("目标 %s 的跟踪失败", g["id"])
                tracking.fail_run(store, self.clock, g["id"], f"{type(e).__name__}: {e}")
                if trigger == "manual":
                    await orbit.tell(f"「{g['goal']}」这轮跟踪没跑成（{type(e).__name__}），细节在日志里。", "goal-run")
                continue
            results.append(res)
            if trigger == "manual":       # 用户要的：周报和告警直接回给用户，不再进早报
                ids = {a["id"] for a in res["alerts"]}
                texts = [a["text"] for a in tracking.pending_alerts(store) if a["id"] in ids]
                if await orbit.tell("\n\n".join([res["digest"], *texts]), "goal-run"):
                    tracking.mark_alerts(store, self.clock, ids, "sent")
                    goals.mark_digests(store, self.clock, [res["run_id"]])
        return results

    def alerts(self) -> Section | None:
        """没抢到第 3 条配额的告警，早报置顶。"""
        rows = tracking.pending_alerts(self.store)
        return Section("**⚠️ 目标告警**\n\n" + "\n\n".join(a["text"] for a in rows),
                       sent=lambda: tracking.mark_alerts(self.store, self.clock, [a["id"] for a in rows], "briefed")) if rows else None

    def urgent(self) -> list[dict]:
        """D73 ⑧：告警也排进第 3 条配额，排在截止日和出发之后；没抢到的留着，第二天早报置顶。"""
        return [{"source": "goal-alert", "text": a["text"], "spare": True,
                 "sent": partial(tracking.mark_alerts, self.store, self.clock, [a["id"]], "sent")}
                for a in tracking.pending_alerts(self.store)[:1]]
