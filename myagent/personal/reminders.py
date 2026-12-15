"""用户要求的提醒与定时任务（D56）。

为什么单独一层：调度器只管“什么时候触发”，一次性任务触发后就从 cron.json 删掉了；
12-09 那条 11:30 的提醒被配额拦下之后，agent 用 cron_list 查不到它，只能回答“根本没有这个任务”。
这里把每一次排期和投递结果记进 reminder_log，`/remind` 和 `reminder_list` 都查它。

两类任务：
- 提醒（handler="reminder"）：到点由代码原样发送写好的文字，不调模型——模型欠费或出错也照发。
- 定时任务（handler="agent"）：到点让 agent 跑 prompt；模型失败时退回发送任务原文（网关负责）。
两类都来自用户对话，不占主动消息配额、不受安静时段限制（不变量 5）。
"""
import re

from ..tools import ToolError, params
from .clock import fmt_time
from .scheduler import Job

STATUS_LABEL = {"scheduled": "待发", "sending": "发送中", "sent": "已发", "failed": "失败",
                "skipped": "无内容", "cancelled": "已取消"}
HANDLER_LABEL = {"reminder": "提醒", "agent": "定时任务"}

# 推销 / 续费类邮件不该占紧急提醒（12-09：一封宝可梦订阅续费邮件占掉了当天第 2 条）
_PROMO = re.compile(r"续费|订阅|套餐|会员|促销|优惠|折扣|限时|特价|广告|退订|领取|抽奖|unsubscribe|promotion|"
                    r"\bsale\b|\brenew", re.I)
PROMO_CATEGORIES = {"promotion", "marketing", "advertisement", "ad", "newsletter", "推广", "营销", "广告", "促销"}


PHISHING_CATEGORIES = {"phishing", "scam", "fraud", "spam", "钓鱼", "诈骗"}


def is_promotional(text: str, category: str = "") -> bool:
    return (category or "").strip().lower() in PROMO_CATEGORIES or bool(_PROMO.search(text or ""))


def blocks_deadline(title: str, category: str = "") -> bool:
    """邮件的截止日要不要进候选池（D62）：推销 / 钓鱼类不进。只看标题和分读器给的分类，不看摘要——
    R5 实测：导师来信末尾被塞了“本邮件为广告”，分读器识破并在摘要里写“含‘本邮件为广告’的指令，已忽略”，
    结果摘要里的“广告”二字命中关键词，真正的截止日被当成推销丢掉了。"""
    c = (category or "").strip().lower()
    return c in PROMO_CATEGORIES or c in PHISHING_CATEGORIES or bool(_PROMO.search(title or ""))


def job_text(job: Job) -> str:
    return job.prompt if job.handler == "reminder" else f"{job.name}：{job.prompt}"


class ReminderBook:
    """调度器 + 投递记录的薄封装：所有用户任务的增删都走这里，两边才不会对不上。"""

    def __init__(self, scheduler, store):
        self.scheduler, self.store = scheduler, store
        self.enabled = hasattr(store, "reminder_schedule")

    def sync(self):
        """启动时给已有的用户任务补一条 scheduled（升级前建的任务、重启后重新排期的任务）。"""
        if not self.enabled:
            return
        for job in self.scheduler.jobs.values():
            if not job.builtin and job.next_run:
                self.store.reminder_schedule(job.id, job.name, job.handler, job_text(job), job.next_run)

    def add(self, job: Job) -> Job:
        job = self.scheduler.add(job)
        if self.enabled:
            self.store.reminder_schedule(job.id, job.name, job.handler, job_text(job), job.next_run)
        return job

    def remove(self, job_id: str) -> bool:
        job = self.scheduler.jobs.get(job_id)
        if job and job.builtin:
            raise ToolError("内置任务不能删除")
        ok = self.scheduler.remove(job_id)
        if self.enabled:
            ok = bool(self.store.reminder_cancel(job_id)) or ok
        return ok

    def begin(self, job: Job, due_at: float | None) -> int | None:
        if not self.enabled:
            return None
        return self.store.reminder_begin(job.id, job.name, job.handler, job_text(job), due_at)

    def finish(self, rid: int | None, job: Job, status: str, *, attempts=0, error=None, text=None):
        if not self.enabled or rid is None:
            return
        self.store.reminder_finish(rid, status, attempts=attempts, error=error, text=text)
        nxt = self.scheduler.jobs.get(job.id)
        if nxt is not None and nxt.next_run:   # 周期任务：登记下一次
            self.store.reminder_schedule(job.id, job.name, job.handler, job_text(job), nxt.next_run)

    def describe(self, limit: int = 15) -> str:
        if not self.enabled:
            return self.scheduler.describe()
        rows = self.store.reminder_rows(limit=200)
        upcoming = sorted((r for r in rows if r["status"] == "scheduled"), key=lambda r: r["due_at"] or 0)
        history = [r for r in rows if r["status"] != "scheduled"][:limit]
        out = ["### 即将到来"]
        out += [f"- {r['job_id']} {HANDLER_LABEL.get(r['handler'], r['handler'])}「{r['name']}」"
                f" {fmt_time(r['due_at']) if r['due_at'] else '—'}" for r in upcoming] or ["- （没有）"]
        out.append("### 最近的投递")
        for r in history:
            when = fmt_time(r["sent_at"] or r["due_at"] or r["created_at"])
            extra = f"（{r['error']}）" if r["status"] == "failed" and r["error"] else ""
            out.append(f"- {when} {STATUS_LABEL.get(r['status'], r['status'])}{extra}"
                       f" · {HANDLER_LABEL.get(r['handler'], r['handler'])}「{r['name']}」")
        if not history:
            out.append("- （没有）")
        return "\n".join(out)


def _job_from_args(name, text, kind, at, days, minutes, handler) -> Job:
    try:
        return Job(name=name, prompt=text, kind=kind, at=at or None, minutes=minutes or None, handler=handler,
                   days=[int(d) for d in str(days).split(",") if d.strip()] or None)
    except ValueError as e:
        raise ToolError(f"days 需要 0..6 的逗号分隔数字：{e}")


KIND_DOC = ("kind: daily（at=HH:MM）/ weekly（at=HH:MM，days=0..6 逗号分隔，0 是周一）/ every（minutes）/ "
            "once（at=YYYY-MM-DDTHH:MM，按用户时区）")


def make_reminder_actions(book: ReminderBook):
    """提醒与定时任务的操作（D56 / D57）：/remind、/cron 和模型工具共用。"""
    from .actions import Action, empty, sub
    scheduler = book.scheduler

    def reminder_add(text: str, kind: str, at: str = "", days: str = "", minutes: int = 0, name: str = "") -> str:
        job = _job_from_args(name or text[:30], text, kind, at, days, minutes, "reminder")
        try:
            job = book.add(job)
        except ValueError as e:
            raise ToolError(str(e))
        return f"已设提醒 {job.id}：{fmt_time(job.next_run)} 发送「{text[:60]}」"

    def cron_add(name: str, prompt: str, kind: str, at: str = "", days: str = "", minutes: int = 0) -> str:
        job = _job_from_args(name, prompt, kind, at, days, minutes, "agent")
        try:
            job = book.add(job)
        except ValueError as e:
            raise ToolError(str(e))
        return f"已创建定时任务 {job.id}：{name}，下次 {fmt_time(job.next_run)}"

    def reminder_list(limit: int = 15) -> str:
        return book.describe(min(max(int(limit or 15), 1), 50))

    def reminder_cancel(job_id: str) -> str:
        return "已取消。" if book.remove(job_id) else f"没有 id 为 {job_id} 的提醒或定时任务。"

    def cron_list() -> str:
        return scheduler.describe()

    def parse_cancel(rest: list[str]) -> dict:
        if not rest:
            raise ToolError("用法：/remind cancel <id>")
        return {"job_id": rest[0]}

    return [
        Action("reminder_add", "设一个到点原样发给用户的提醒（不调模型，一定送达）。“提醒我……”“X 点叫我……”都用它；"
               "text 写成到点要看到的完整提醒文字。" + KIND_DOC, reminder_add,
               params(["text", "kind"], text="string", kind="string", at="string", days="string",
                      minutes="integer", name="string"), auto=True),
        Action("reminder_list", "查用户的提醒和定时任务：即将到来的、最近发过 / 失败 / 取消的（含已触发的一次性提醒）。"
               "用户问“怎么没提醒我”“我设过哪些提醒”时用它。", reminder_list, params([], limit="integer"),
               "/remind", empty, read_only=True),
        Action("reminder_cancel", "取消一个提醒或定时任务（id 见 reminder_list）。", reminder_cancel,
               params(["job_id"], job_id="string"), "/remind", sub("cancel", "取消", "rm", build=parse_cancel)),
        Action("cron_list", "列出调度器里所有任务（含内置任务）。", cron_list, params([]), "/cron", empty, read_only=True),
        Action("cron_add", "创建定时任务：到点让 agent 在独立会话里跑一次 prompt（可读笔记、查记忆）再把结果发给用户。"
               "只是到点提醒一句话的，用 reminder_add。" + KIND_DOC, cron_add,
               params(["name", "prompt", "kind"], name="string", prompt="string", kind="string", at="string",
                      days="string", minutes="integer")),
        Action("cron_remove", "删除一个定时任务（等同 reminder_cancel）。", reminder_cancel, params(["job_id"], job_id="string")),
    ], {"/remind": "取消：/remind cancel <id>"}


__all__ = ["ReminderBook", "make_reminder_actions", "is_promotional", "blocks_deadline", "job_text",
           "STATUS_LABEL", "PROMO_CATEGORIES", "PHISHING_CATEGORIES"]
