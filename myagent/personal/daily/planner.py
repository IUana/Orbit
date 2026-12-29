"""今日计划筛选器（D31）：完全由代码从候选里按优先级和空闲时间挑 1–3 件事。

候选由扩展交（事件 plan），排好的先后是：
10 48 小时内的邮件截止日 · 20 学习（目标今天该推进的步骤 → 到期复习 → 学习路径的下一步 → 搁置的疑问）· 60 待读论文 ·
90 同时在做的几件（底座）。主线（15）排在截止日后面，见 plan_candidates
"""
from .. import focus, follow

MAIN, FOCUS = 15, 90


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


def plan_candidates(host, store, clock) -> list[dict]:
    """全部候选，按优先级排好、去重。早报取前几件；画像页的“先练什么”取第一件学习类的（D76 ⑥），两处用同一个排序。
    照重点清单调整（D100）：为主线做的事提到主线的位置，有它们就不用再写一行光秃秃的主线；为先放着的事服务的不出现。
    候选可以带 of：它属于哪条路径、哪个目标（"task:编号"），没带就按标题认；带 later 的是用户说过“想做的时候再做”的，清单上没有它就不排。"""
    own, side = focus.plan(store, clock)
    of, wait, seen, urgent, main, rest = focus.serving(store), follow.stopping(store), set(), [], [], []
    for item in host.flat("plan", own=[(MAIN, lambda: own), (FOCUS, lambda: side)]):
        if (key := (item["kind"], item["ref_id"])) in seen or item in own:
            continue
        seen.add(key)
        if item["kind"] == "deadline":           # 截止日不管清单，一律照提
            urgent.append(item)
            continue
        whose = item.get("of") or f"{item['kind']}:{item['ref_id']}"
        if whose in wait:                        # 正在问用户要不要停的，先不排
            continue
        x = of(whose, item["title"]) if item["kind"] != focus.BLOCK else None
        if x is None and item.get("later"):
            continue
        if x is None or x["level"] == "side":
            rest.append(item)
        elif x["level"] == "main":
            main.append({**item, "detail": f"主线「{x['text']}」· {item['detail']}"})
    return [*urgent, *(main or own), *rest]
