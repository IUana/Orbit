"""今日计划筛选器（D31）：完全由代码从候选里按优先级和空闲时间挑 1–3 件事。

候选由扩展交（事件 plan），排好的先后是：
10 48 小时内的邮件截止日 · 20 学习（目标今天该推进的步骤 → 到期复习 → 学习路径的下一步 → 搁置的疑问）· 60 待读论文 ·
90 用户写的 current_focus（底座）
"""
FOCUS = 90


def plan_capacity(free_info: dict | None) -> int:
    """按日历可用空闲时长与最大连续块决定今日安排几件事（1–3）。"""
    if not free_info:
        return 3
    free_hours = float(free_info.get("free_hours", 8.0))
    max_block = float(free_info.get("max_block_hours", free_hours))
    if free_hours < 2.0 or max_block < 1.0:
        return 1
    if free_hours < 5.0:
        return 2
    return 3


def plan_candidates(host, store) -> list[dict]:
    """全部候选，按优先级排好、去重。早报取前几件；画像页的“先练什么”取第一件学习类的（D76 ⑥），两处用同一个排序。"""
    picked, seen = [], set()
    for item in host.flat("plan", own=[(FOCUS, lambda: _focus(store))]):
        key = (item["kind"], item["ref_id"])
        if key not in seen:
            seen.add(key)
            picked.append(item)
    return picked


def _focus(store) -> list[dict]:
    block = store.block("current_focus")
    lines = [line.strip().lstrip("-*• ").strip() for line in (block["value"] if block else "").splitlines()]
    return [{"kind": "current_focus", "title": t[:80], "detail": "来自当前学习重心（current_focus）", "ref_id": f"focus:{i}"}
            for i, t in enumerate(lines) if t]
