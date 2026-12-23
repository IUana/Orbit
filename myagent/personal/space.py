"""当前空间（D40，D78 起两个）：学习 / 生活。全部由代码判定，不调模型（不变量 6）。

- 当前空间 = 主会话日志里最后一条 space_switch 事件；没有就是学习。自动换会话回到学习；用户自己 /new 时留在原空间（D78）。
- 切换方式：/space 显式切换；命令隐含切换（/沉淀、/复盘 → 学习，/记账、/trip → 生活）。
- 切换写进会话日志（不变量 11），也记一条 SPACE_SWITCH 到 memory_events，/inspect 时间线能看到。
- 两个空间的回答方式不同（MODE）：随 <context> 块给模型，因此落进会话日志（不变量 2），不改 system prompt。
- 底层常量和 ContextVar 在 memory/scope.py（store / retriever 也要用，放在 memory 包里避免循环 import）。
"""
from .memory.scope import DEFAULT_SPACE, GLOBAL, LABEL, SPACES, normalize, space_at

# 命令 → 隐含切换到的空间
IMPLIED = {"/沉淀": "study", "/spot": "study", "/复盘": "study", "/测验": "study", "/路径": "study",
           "/记账": "life", "/trip": "life"}

# D78：每个空间怎么回答。写成一句话放进 <context>，用户这句话有别的要求时以用户为准
MODE = {
    "study": "学习搭档：把道理讲透，先给直觉再给推导或例子，联系用户学过的知识点；讲完可以问一个检查理解的小问题",
    "life": "生活管家：先办事、先给结论，几句话说完；不讲课、不出题，也不主动把话题带到论文、学习计划和复习",
}


def current_space(session) -> str:
    return space_at(session.events) if session is not None else DEFAULT_SPACE


def implied_space(cmd: str, current: str) -> str | None:
    return IMPLIED.get(cmd)


def switch_space(session, store, space: str, *, reason: str, actor: str = "user") -> bool:
    """切到 space；已经在这个空间就什么都不写。返回是否真的切换了。"""
    if space not in SPACES:
        raise ValueError(f"未知空间 {space}")
    old = current_space(session)
    if old == space:
        return False
    session.append("space_switch", space=space, previous=old, reason=reason)
    with store.db:
        store.log("SPACE_SWITCH", None, old, space, actor, reason)
    return True


def describe_spaces(store, current: str) -> str:
    counts = {r[0]: r[1] for r in store.db.execute(
        "SELECT space, COUNT(*) FROM memories WHERE valid_to IS NULL GROUP BY space")}
    parts = [f"{'▶ ' if s == current else ''}{LABEL[s]}（{s}）{counts.get(s, 0)} 条" for s in SPACES]
    parts.append(f"全局（global）{counts.get(GLOBAL, 0)} 条")
    return ("当前空间：" + LABEL[current] + "\n" + "\n".join(f"- {p}" for p in parts)
            + "\n用 /space 学习 | 生活 切换；召回只看当前空间和全局。"
              "\n把一条记忆设为各空间都可见：/memory space <id> global")


__all__ = ["IMPLIED", "MODE", "current_space", "implied_space", "switch_space", "describe_spaces", "normalize", "LABEL",
           "SPACES", "GLOBAL", "DEFAULT_SPACE"]
