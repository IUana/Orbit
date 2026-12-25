"""任务账本的操作（D41 / D57）：/task、模型工具和任务页的按钮共用；晚间消息里问到期的任务怎么办。表在 personal/tasks.py。"""
from datetime import datetime

from ...personal.actions import Action, empty
from ...personal.tasks import KEEP_DAYS, expired_tasks, list_tasks, set_status, snooze, task_view_counts
from ...tools import ToolError, params

SOURCE_LABEL = {"task": "任务", "reading": "待读论文", "reminder": "提醒", "question": "疑问"}


def format_tasks(store, clock, tz) -> str:
    tasks = list_tasks(store)
    lines = ["进行中的任务："]
    for t in tasks:
        due = f"，截止 {datetime.fromtimestamp(t['deadline'], tz):%m-%d}" if t["deadline"] else ""
        ttl = f"，{datetime.fromtimestamp(t['expires_at'], tz):%m-%d} 到期询问" if t["expires_at"] else ""
        lines.append(f"- `{t['id']}` [{t['kind']} · {t['space']} · {t['status']}] {t['goal']}{due}{ttl}")
    if not tasks:
        lines.append("- （无。行程、学习路径这类要几天才做得完的事确认后会列在这里）")
    counts = task_view_counts(store)
    if counts:
        lines.append("统一视图（未完成 / 完成 / 关闭）：" + "；".join(
            f"{SOURCE_LABEL.get(s, s)} {c.get('open', 0)}/{c.get('done', 0)}/{c.get('closed', 0)}"
            for s, c in sorted(counts.items())))
    return "\n".join(lines)


def evening_section(store, clock, tz) -> str | None:
    """晚间消息里的“到期任务”一节：不删、不自动关，问用户。"""
    due = expired_tasks(store, clock)
    if not due:
        return None
    lines = ["**⏳ 到期的任务（继续 / 改期 / 关闭？）**"]
    for t in due:
        lines.append(f"- {t['goal']}（`{t['id']}`）→ `/task keep {t['id']}` 继续 7 天 · "
                     f"`/task snooze {t['id']} 天数` 改期 · `/task close {t['id']}` 关闭 · `/task done {t['id']}` 已完成")
    return "\n".join(lines)


TASK_USAGE = "用法：/task done|close <id> · keep <id>（续 7 天）· snooze <id> <天数>"


def make_task_actions(store, clock):
    """任务账本的操作（D57）：/task 和模型工具共用。改状态是软操作（行还在），所以是自动档。"""
    def task_list() -> str:
        return format_tasks(store, clock, clock.now().tzinfo)

    def task_update(task_id: str, action: str, days: float = 0) -> str:
        tz = clock.now().tzinfo
        try:
            if action in ("done", "close"):
                t = set_status(store, clock, task_id, "done" if action == "done" else "closed")
                return f"任务 {t['id']} 已标记为 {t['status']}。"
            if action == "keep":
                t = snooze(store, clock, task_id, KEEP_DAYS)
            elif action == "snooze":
                t = snooze(store, clock, task_id, float(days))
            else:
                raise ToolError("action 只能是 done / close / keep / snooze")
        except ValueError as e:
            raise ToolError(str(e))
        return f"任务 {t['id']} 下次在 {datetime.fromtimestamp(t['expires_at'], tz):%m-%d %H:%M} 再问。"

    def parse_update(arg: str) -> dict | None:
        w = arg.split()
        if not w or w[0] not in ("done", "close", "keep", "snooze"):
            return None
        if (w[0] == "snooze" and len(w) != 3) or (w[0] != "snooze" and len(w) != 2):
            raise ToolError(TASK_USAGE)
        try:
            return {"task_id": w[1], "action": w[0], **({"days": float(w[2])} if w[0] == "snooze" else {})}
        except ValueError:
            raise ToolError("天数要是数字")

    return [
        Action("task_list", "列出进行中的任务（行程等）和统一视图里各来源的未完成 / 完成 / 关闭数。", task_list, params([]),
               "/task", empty, read_only=True),
        Action("task_update", "改任务状态：done 完成 / close 关闭 / keep 续 7 天 / snooze 推迟 days 天。task_id 见 task_list。",
               task_update, params(["task_id", "action"], task_id="string", action="string", days="number"),
               "/task", parse_update, auto=True),
    ], {"/task": TASK_USAGE}
