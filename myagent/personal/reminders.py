"""用户要求的提醒与定时任务（D56）。

为什么单独一层：调度器只管“什么时候触发”，一次性任务触发后就从 cron.json 删掉了；
12-09 那条 11:30 的提醒被配额拦下之后，agent 用 cron_list 查不到它，只能回答“根本没有这个任务”。
这里把每一次排期和投递结果记进 reminder_log，`/remind` 和 `reminder_list` 都查它。

两类任务：
- 提醒（handler="reminder"）：到点由代码原样发送写好的文字，不调模型——模型欠费或出错也照发。
- 定时任务（handler="agent"）：到点让 agent 跑 prompt；模型失败时退回发送任务原文（网关负责）。
两类都来自用户对话，不占主动消息配额、不受安静时段限制（不变量 5）。
"""

from ..tools import ToolError
from .clock import fmt_time
from .scheduler import Job

STATUS_LABEL = {"scheduled": "待发", "sending": "发送中", "sent": "已发", "failed": "失败",
                "skipped": "无内容", "cancelled": "已取消"}
HANDLER_LABEL = {"reminder": "提醒", "agent": "定时任务"}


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
        self.store.reminder_give_up_interrupted()      # 上次正在发、重试还没完就关机了：当成没发出去，连上之后补报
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
