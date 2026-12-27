"""生活扩展（D83 从网关搬出来的官方核心，一直开着）：提醒和定时任务、任务账本、手动记账、只读日历。

记账和日历可以单独关掉（清单的 [switches]，写在 PA_MODULES 里）。提醒的排期和投递归底座：别的扩展关掉、模型欠费，到点也要发得出去。
"""
import asyncio
import logging

from ...personal.memory_view import memory_item, recall_index
from ...personal.profile_view import gist
from ...personal.tasks import list_tasks
from .api import calendar_texts, calendar_urls, parse_ics
from .calendar import compute_free_blocks
from .ledger import brief_lines, is_entry, make_ledger_actions, month_summary, undo_rule
from .reminders import make_reminder_actions
from .tasks import evening_section, make_task_actions
from .week import week_calendar

log = logging.getLogger("myagent.life")


def register(orbit):
    life = Life(orbit)
    store, clock = orbit.store, orbit.clock
    for make in (lambda: make_task_actions(store, clock), lambda: make_reminder_actions(orbit.reminders)):
        actions, usage = make()
        orbit.usage.update(usage)
        for action in actions:
            orbit.action(action)
    orbit.on("evening", lambda: evening_section(store, clock, clock.now().tzinfo), order=70)
    orbit.on("home", life.next_reminder, order=10)
    orbit.on("page", life.page)
    orbit.on("day", life.today)          # 日历关掉时 calendar_urls 是空的，这两处就当没有日程
    orbit.request(("profile_calendar",), life.calendar_request, slow=True)
    orbit.request(("tasks_update", "tasks_cancel_reminder"), life.tasks_request)
    if orbit.switch("ledger"):
        path = orbit.home / "ledger_rules.toml"
        actions, usage = make_ledger_actions(store, clock, path, trip_for=life.link, said=orbit.last_said, show_card=orbit.show_card,
                                             turns=lambda: [t["text"] for t in orbit.session.user_turns()])
        orbit.usage.update(usage)
        for action in actions:       # 记账的那一轮不抽长期记忆：账目不是记忆（不变量 11）；归类规则存在规则文件里，也不再记一份
            orbit.action(action, space="life" if action.name in ("ledger_add", "ledger_budget", "ledger_summary") else None,
                         not_memory=action.name in ("ledger_add", "ledger_rule_add"))
        orbit.card("ledger_rule", lambda value: undo_rule(path, value), toasts={"off": "好，不记了"})
        orbit.occasion("ledger", "记账", "记账、查账时怎么做；某样东西归哪一类不算，用 ledger_rule_add")
        orbit.on("plain", is_entry)
        orbit.on("morning", life.money, order=70)
        orbit.on("home", life.month, order=110)


class Life:
    CALENDAR_TTL = 600          # 画像页的日历缓存多久：订阅源一般十几分钟才变一次

    def __init__(self, orbit):
        self.orbit, self.store, self.clock = orbit, orbit.store, orbit.clock
        self.week: tuple[float, list[str]] | None = None      # （取到的时间, ICS 原文），只在内存里

    # ---------------- 记账 ----------------
    def link(self, ts: float) -> str | None:
        """这一天的账关联到哪个事项（行程期间的账归那次行程）。"""
        return next(iter(self.orbit.ask("ledger_link", ts)), None)

    def money(self) -> str | None:        # D39，代码算；每月 1 号附上月总额
        lines = brief_lines(self.store, self.clock)
        return "**💰 记账提醒**\n" + "\n".join(lines) if lines else None

    def _month(self) -> dict:
        now = self.clock.now()
        return month_summary(self.store, now.strftime("%Y-%m"), now.tzinfo)

    def month(self) -> list[dict]:
        s, month = self._month(), self.clock.now().month
        if not s["count"]:
            return []
        spent = "、".join(f"{v:g} {'元' if c == 'CNY' else c}" for c, v in s["totals"].items())
        total = next((b for b in s["budgets"] if b["category"] == "总"), None)
        return [{"space": "life", "icon": "life", "text": f"{month} 月花了 {spent}" + (f"，预算 {total['cap']:g} 元" if total else ""),
                 "page": "profile", "tab": "life"}]

    # ---------------- 日历 ----------------
    async def today(self) -> dict | None:
        """今天的日程和空闲时间。读不了就当没有日程，早报照常出。"""
        if not calendar_urls(self.orbit):
            return None
        now = self.clock.now()
        try:
            events = [e for text in await calendar_texts(self.orbit) for e in parse_ics(text, now.date(), tz=now.tzinfo)]
        except Exception as e:
            log.warning("日历读取失败：%r", e)
            return None
        return compute_free_blocks(sorted(events, key=lambda e: e["start_ts"]), now.date(), tz=now.tzinfo)

    async def calendar_request(self, msg: dict) -> dict:
        """画像页的一周日历。要联网，本机渠道把它放在单独的任务里跑；只给起止时间，出错只给错误类型
        （订阅链接本身就是凭证，不能带出去）。"""
        out = {"configured": bool(calendar_urls(self.orbit)), "days": []}
        if not out["configured"]:
            return out
        now = self.clock.now()
        try:
            if self.week is None or self.clock.time() - self.week[0] >= self.CALENDAR_TTL:
                self.week = (self.clock.time(), await calendar_texts(self.orbit))
            out["days"] = await asyncio.to_thread(week_calendar, self.week[1], now, quiet=self.orbit.cfg.quiet_hours)
        except Exception as e:
            log.warning("画像页读取日历失败：%s", type(e).__name__)
            out["error"] = type(e).__name__
        return out

    # ---------------- 提醒、任务页、画像页 ----------------
    def _upcoming(self) -> list:
        jobs = self.orbit.reminders.scheduler.jobs.values()
        return sorted((j for j in jobs if not j.builtin and j.enabled and j.next_run), key=lambda j: j.next_run)

    def next_reminder(self) -> list[dict]:
        j = next((j for j in self._upcoming() if j.next_run >= self.clock.time()), None)
        return [{"space": "life", "icon": "bell", "ts": j.next_run, "text": j.name, "page": "tasks"}] if j else []

    def page(self, name: str) -> dict | None:
        if name == "tasks":
            return {"tasks": self._tasks(), "reminders": self._reminders()}
        if name == "profile":
            return {"life": self._profile(), "calendar": bool(calendar_urls(self.orbit))}

    def _tasks(self) -> list[dict]:
        return [{k: t.get(k) for k in ("id", "kind", "goal", "space", "status", "deadline", "expires_at")}
                for t in list_tasks(self.store) if t["kind"] not in ("path", "goal")]        # 路径和目标各有自己的区块 / 页面

    def _reminders(self) -> list[dict]:
        jobs = self.orbit.reminders.scheduler.jobs
        rows = [r for r in self.store.reminder_rows(status="scheduled", limit=200)
                if (job := jobs.get(r["job_id"])) is not None and not job.builtin]
        return [{"id": r["job_id"], "name": r["name"], "kind": r["handler"], "text": (r.get("text") or "")[:200], "due_at": r["due_at"],
                 "repeat": jobs[r["job_id"]].kind != "once"} for r in sorted(rows, key=lambda r: r["due_at"] or 0)]

    def _profile(self) -> dict:
        idx = recall_index(self.store)
        ledger = None
        if self.orbit.switch("ledger"):
            s = self._month()
            ledger = {"month": self.clock.now().month, "count": s["count"], "totals": s["totals"], "budgets": s["budgets"]}
        return {"facts": [{**memory_item(self.store, m, idx), "short": gist(m["text"])["text"]}
                          for m in self.store.select(("fact",), spaces=["life"])],
                "ledger": ledger,
                "reminders": [{"name": j.name, "at": j.next_run, "repeat": j.kind != "once"} for j in self._upcoming()[:20]]}

    async def tasks_request(self, msg: dict) -> dict:
        """任务页的按钮：用户亲手点的，等同斜杠命令，直接调同一个 Action（D57），不再弹审批。"""
        id_ = str(msg.get("id") or "")
        if msg["type"] == "tasks_cancel_reminder":
            text = await self.orbit.call("reminder_cancel", job_id=id_)
        elif msg.get("action") in ("done", "close"):
            text = await self.orbit.call("task_update", task_id=id_, action=msg["action"])
        else:
            raise ValueError("只能标记完成或关闭")
        return {"type": "tasks_result", "text": text, **self.orbit.page("tasks")}
