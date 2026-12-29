"""内部名字 → 给人看的叫法（D83）：定时任务、消息来源、轨迹里的一步、工具在做什么。

一处写好，轨迹页、桌面端和 TUI 共用（连上网关时发过去）。这里只写底座自己的，扩展的写在清单的 [names] 里；
没开的扩展也算，不然关掉之后旧轨迹里的名字就变回英文了。写法：
- "venue-refresh"：完整的名字；- "quiz_*"：这个开头的工具，几个都对得上时取最长的；
- "judgment:*" / "judgment:update"：轨迹里这一类（冒号前）的标题，{name} 换成记录里的名字。
"""
from functools import cache

from .manifest import bundled

BASE = {
    "run": "对话", "cron": "定时任务", "memory": "记忆整理", "brief": "早晚消息", "card": "卡片按钮", "ws": "渠道连接", "error": "异常",
    "morning-brief": "早报", "evening-checkin": "晚间消息", "nightly-maintenance": "夜间整理", "daily-review": "每日回顾",
    "metrics-weekly": "每周指标", "heartbeat": "例行巡检", "urgent-check": "截止日检查", "resend": "补发没送达的消息", "morning": "早报", "evening": "晚间消息",
    "facts": "抽取事实", "reflection": "归纳", "dream": "整理画像", "nightly": "夜间整理", "memory:archive": "整理旧会话",
    "direct": "提醒", "missed-reminders": "错过的提醒", "restart": "网关重启", "extension": "扩展已停用",
    "memory_*": "查记忆", "memory_fix": "核对一条记忆", "chat_history*": "翻以前的对话", "rule_*": "记规则", "rule_list": "看规则", "focus_*": "改重点清单", "focus_list": "看重点清单", "follow_*": "改跟着旧安排的几处", "task_resume": "接着做没做完的事", "core_memory_*": "更新对你的了解", "goal_*": "更新目标", "decision_*": "整理决定", "config_*": "改设置",
    "self_docs*": "查自己的说明书", "write_*": "写笔记", "note_*": "写笔记", "read_*": "读笔记", "list_*": "读笔记", "search_notes*": "读笔记",
    "grep*": "读笔记", "brief_*": "翻早报",
}


@cache
def table() -> dict[str, str]:
    return {**{k: v for m in bundled().values() for k, v in m.names.items()}, **BASE}


def title(kind: str, name: str) -> str:
    """轨迹里一条记录的标题。kind 是哪一类，name 是记录里的名字，可能带“:细节”。"""
    names = table()
    head, _, rest = name.partition(":")
    if pattern := names.get(f"{kind}:{head}") or names.get(f"{kind}:*"):
        return pattern.replace("{name}", name)
    if head not in names:
        return name
    return names[head] + (f"：{rest}" if rest else "")
