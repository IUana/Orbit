"""功能模块开关（D70 ⑦）：首启向导里勾选，没勾的模块不出现在工具列表、斜杠命令和早报里。

为什么按模块关而不是全开：新用户不一定做科研、不一定记账，开箱就推安全顶会论文、给模型一堆用不上的工具，
既不相关又多占 prompt。记忆、提醒、任务、空间、笔记这些是底座，不能关。
模块名存在 PA_MODULES（逗号分隔），默认全开——老用户升级后行为不变。
"""

MODULES = {
    "learning": "学习助理（知识点、测验、学习路径、复盘）",
    "papers": "论文早报",
    "ledger": "记账",
    "travel": "差旅规划",
    "mail": "邮件摘要",
    "calendar": "日历",
}
DEFAULT = ",".join(MODULES)

# 只列属于某个模块的工具；不在表里的是底座工具，永远可用（tests/test_onboarding.py 核对表里的名字都真实存在）
MODULE_TOOLS = {
    "learning": {"kg_query", "spot_read", "learn_path", "path_show", "review_start", "playbook_preview",
                 "playbook_cancel", "playbook_use", "quiz_start", "quiz_next", "quiz_hint", "quiz_grade", "quiz_cancel"},
    "papers": {"papers_refresh", "papers_status", "brief_feedback", "arxiv_search"},
    "ledger": {"ledger_add", "ledger_list", "ledger_summary", "ledger_undo", "ledger_budget", "ledger_rules", "ledger_rule_add"},
    "travel": {"travel_plan", "travel_revise", "trip_show"},
}
MODULE_COMMANDS = {
    "learning": {"/沉淀", "/复盘", "/测验", "/路径", "/vault"},
    "papers": {"/papers", "/feedback"},
    "ledger": {"/记账"},
    "travel": {"/trip"},
}
_TOOL_OF = {t: m for m, ts in MODULE_TOOLS.items() for t in ts}
_CMD_OF = {c: m for m, cs in MODULE_COMMANDS.items() for c in cs}


def parse(value: str | None) -> set[str]:
    """PA_MODULES → 模块集合。没设置 = 全开；写了不认识的名字就忽略（校验在 settings 里做）。"""
    if value is None or not str(value).strip():
        return set(MODULES)
    return {m.strip() for m in str(value).replace("，", ",").split(",") if m.strip() in MODULES}


def tool_module(name: str) -> str | None:
    return _TOOL_OF.get(name)


def command_module(cmd: str) -> str | None:
    return _CMD_OF.get(cmd)


def disabled_hint(module: str) -> str:
    return f"{MODULES[module]}模块没有开启。可以在设置里打开，或者在首启向导里勾选。"
