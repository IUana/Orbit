"""提醒与定时任务的操作（D56 / D57）：/remind、/cron 和模型工具共用。排期、投递和记录归底座（personal/reminders.py）。"""
from ...personal.actions import Action, empty, sub
from ...personal.clock import WEEKDAYS, fmt_time
from ...personal.memory.text import flat
from ...personal.reminders import HANDLER_LABEL, ReminderBook
from ...personal.scheduler import Job
from ...tools import ToolError, params


def _job_from_args(name, text, kind, at, days, minutes, handler) -> Job:
    try:
        return Job(name=name, prompt=text, kind=kind, at=at or None, minutes=minutes or None, handler=handler,
                   days=[int(d) for d in str(days).split(",") if d.strip()] or None)
    except ValueError as e:
        raise ToolError(f"days 需要 0..6 的逗号分隔数字：{e}")


KIND_DOC = ("kind: daily（at=HH:MM）/ weekly（at=HH:MM，days=0..6 逗号分隔，0 是周一）/ every（minutes）/ "
            "once（at=YYYY-MM-DDTHH:MM，按用户时区）")


def when_of(job: Job) -> str:
    """什么时候发，写成人能看懂的话：每周一、三、五 19:30。"""
    if job.kind == "daily":
        return f"每天 {job.at}"
    if job.kind == "weekly":
        return f"每周{'、'.join(WEEKDAYS[d] for d in sorted(job.days or []))} {job.at}"
    if job.kind == "every":
        return f"每 {job.minutes} 分钟"
    return fmt_time(job.next_run) if job.next_run else str(job.at or "")


def make_reminder_actions(book: ReminderBook):
    """提醒与定时任务的操作（D56 / D57）：/remind、/cron 和模型工具共用。"""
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

    def describe_cancel(args: dict) -> str:
        """审批卡片上写清楚取消的是哪一条：参数里只有编号，用户对不上。"""
        job_id = str(args.get("job_id") or "")
        job = scheduler.jobs.get(job_id)
        if job is None:
            return f"没有编号为 {flat(job_id, 20)} 的提醒，允许了也不会取消任何东西"
        what = f"{HANDLER_LABEL.get(job.handler, '任务')}「{flat(job.prompt if job.handler == 'reminder' else job.name, 60)}」"
        if job.builtin:
            return f"{what}是系统内置的，取消不了"
        return f"取消{what}（{when_of(job)}），之后不会再{'发' if job.handler == 'reminder' else '运行'}"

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
                      minutes="integer", name="string"), auto=True, outside=True),
        Action("reminder_list", "查用户的提醒和定时任务：即将到来的、最近发过 / 失败 / 取消的（含已触发的一次性提醒）。"
               "用户问“怎么没提醒我”“我设过哪些提醒”时用它。", reminder_list, params([], limit="integer"),
               "/remind", empty, read_only=True),
        Action("reminder_cancel", "取消一个提醒或定时任务（id 见 reminder_list）。", reminder_cancel,
               params(["job_id"], job_id="string"), "/remind", sub("cancel", "取消", "rm", build=parse_cancel),
               describe=describe_cancel, outside=True),
        Action("cron_list", "列出调度器里所有任务（含内置任务）。", cron_list, params([]), "/cron", empty, read_only=True),
        Action("cron_add", "创建定时任务：到点让 agent 在独立会话里跑一次 prompt（可读笔记、查记忆）再把结果发给用户。"
               "只是到点提醒一句话的，用 reminder_add。" + KIND_DOC, cron_add,
               params(["name", "prompt", "kind"], name="string", prompt="string", kind="string", at="string",
                      days="string", minutes="integer"), outside=True),
        Action("cron_remove", "删除一个定时任务（等同 reminder_cancel）。", reminder_cancel, params(["job_id"], job_id="string"),
               describe=describe_cancel, outside=True),
    ], {"/remind": "取消：/remind cancel <id>"}
