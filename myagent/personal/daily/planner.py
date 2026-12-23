"""今日学习计划筛选器（D31）。

完全由代码从 5 类候选池按优先级与日历空闲时段挑选 1–3 件事：
1. 24–48 小时内到期的邮件截止日 / 紧急提醒（reminders）
2. 到期复习的 Spot（或 W4 之前回退到 concepts 薄弱概念）
1.5 学习目标今天该推进的步骤（D73：剩余步骤 ÷ 剩余天数，每天重算）与验收提醒
2.5 没被学习目标包住的学习路径：第一个未达标步骤（D66）
3. 搁置超过 7 天的未决疑问（questions）
4. 待读队列中的论文（reading_queue）
5. current_focus 核心记忆目标
"""
import math

from ..clock import fmt_time
from ..review_filter import filter_reviewable, is_reviewable_concept


def _retention(row: dict, now: float) -> float:
    last_rev = row.get("last_review")
    h = max(1.0, float(row.get("half_life_days") or 1.0))
    if last_rev is None:
        return 0.0
    dt_days = max(0.0, (now - float(last_rev)) / 86400.0)
    return 2.0 ** (-dt_days / h)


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


def select_daily_plan(
    store,
    clock,
    *,
    free_info: dict | None = None,
    include_legacy_concepts: bool = False,
) -> list[dict]:
    """从 5 类候选池确定性筛选今日 1–3 件任务。"""
    return plan_candidates(store, clock, include_legacy_concepts=include_legacy_concepts)[:plan_capacity(free_info)]


def plan_candidates(store, clock, *, include_legacy_concepts: bool = False) -> list[dict]:
    """全部候选，按优先级排好、去重。早报取前几件；画像页的“先练什么”取第一件学习类的（D76 ⑥），两处用同一个排序。

    白名单准入原则（D24）：每日复习默认只从用户确认沉淀的 spots 表挑选，
    不再自动回退读取后台静默抽取的旧 concepts 表，避免排障/配置噪声污染每日计划。
    """
    now = clock.time()
    candidates: list[dict] = []

    # 1. 48 小时内到期的邮件/提醒截止日（已经过了的不再列：以前少了下界，过期的天天出现）
    soon_cutoff = now + 48 * 3600
    for r in store.list_reminders(status="open"):
        if now <= float(r["due_at"]) <= soon_cutoff:
            candidates.append({
                "kind": "deadline",
                "title": r["text"],
                "detail": f"截止时间 {fmt_time(float(r['due_at']))}",
                "ref_id": r["id"],
            })

    # 1.5 学习目标（D73 ⑭）：有截止日，排在截止日提醒之后、到期复习之前。目标里还没轮到的步骤
    # （排在以后几天的）不当作“到期复习”提前塞进来，否则分摊就失效了：没复习过的 spot R=0，天天算到期
    from ..learning import plan_items as goal_plan_items
    from ..vault.placeholders import PRACTISED
    goal_items, covered, scheduled = goal_plan_items(store, clock)
    candidates += goal_items

    # 2. 到期复习的 spot（R <= 0.7 或 due <= now）；默认不回退旧 concepts 表
    spot_rows = filter_reviewable([dict(r) for r in store.db.execute(f"SELECT * FROM spots WHERE {PRACTISED}")
                                   if r["id"] not in scheduled])
    if spot_rows:
        due_spots = []
        for sp in spot_rows:
            r_val = _retention(sp, now)
            is_due = (sp["due"] is not None and float(sp["due"]) <= now) or r_val <= 0.7
            if is_due:
                priority = (float(sp.get("importance") or 1.0) + 1.0) * (1.0 - r_val)
                due_spots.append((priority, r_val, sp))
        due_spots.sort(key=lambda x: x[0], reverse=True)
        for _, r_val, sp in due_spots[:3]:
            candidates.append({
                "kind": "review_spot",
                "title": f"复习概念：{sp['title']}",
                "detail": f"level={sp['level']}，记忆保留率 R≈{r_val:.2f}",
                "ref_id": sp["id"],
            })
    elif include_legacy_concepts:
        weak_concepts = filter_reviewable(
            [
                dict(r) for r in store.db.execute(
                    "SELECT id, name, mastery FROM concepts WHERE mastery < 0.7 ORDER BY mastery ASC"
                )
            ],
            key="name",
        )[:3]
        for c in weak_concepts:
            candidates.append({
                "kind": "review_concept",
                "title": f"复习概念：{c['name']}",
                "detail": f"当前掌握度 {c['mastery']:.2f}",
                "ref_id": str(c["id"]),
            })

    # 2.5 学习路径的下一步（D66 ⑤）：已经作为到期复习列过的 spot 不重复；被学习目标包住的路径由目标排
    from ..vault.paths import next_steps
    listed = {c["ref_id"] for c in candidates if c["kind"] in ("review_spot", "goal_step")}
    for task, step in next_steps(store, clock):
        if step["id"] in listed or task["id"] in covered:
            continue
        candidates.append({
            "kind": "path_step",
            "title": f"学习路径「{task['goal'][:40]}」下一步：{step['title']}",
            "detail": "还没学过：先让我讲一遍，再出题" if step["last_review"] is None else
                      f"level={step['level']}，R≈{step['R']:.2f}" + ("，有未解决的误解" if step["blocking"] else ""),
            "ref_id": step["id"],
        })

    # 3. 搁置超过 7 天的未决疑问（剔除挂靠在脏 spot 下的疑问）
    stale_cutoff = now - 7 * 86400
    q_rows = store.db.execute(
        "SELECT q.id, q.spot_id, q.text, COALESCE(q.touched_at, q.created_at) AS t, s.title AS spot_title"
        " FROM questions q LEFT JOIN spots s ON s.id = q.spot_id"
        " WHERE q.status = 'open' AND (q.snooze_until IS NULL OR q.snooze_until <= ?)"
        " AND COALESCE(q.touched_at, q.created_at) <= ?"
        " ORDER BY t ASC",
        (now, stale_cutoff),
    ).fetchall()
    added_q = 0
    for q in q_rows:
        if q["spot_title"] and not is_reviewable_concept(q["spot_title"]):
            continue
        days = max(7, int((now - float(q["t"])) // 86400))
        candidates.append({
            "kind": "shelved_question",
            "title": f"处理搁置疑问：{q['text'][:60]}",
            "detail": f"已搁置 {days} 天，建议推进或关闭",
            "ref_id": q["id"],
        })
        added_q += 1
        if added_q >= 3:
            break

    # 4. 待读队列里的论文
    for rq in store.list_reading_queue(status="queued", limit=3):
        candidates.append({
            "kind": "reading_queue",
            "title": f"精读论文：{rq['title'][:80]}",
            "detail": rq.get("url") or "来自待读队列",
            "ref_id": str(rq["item_id"]),
        })

    # 5. current_focus 目标
    focus_block = store.block("current_focus")
    if focus_block and focus_block["value"].strip():
        for idx, line in enumerate(focus_block["value"].splitlines()):
            clean = line.strip().lstrip("-*• ").strip()
            if clean:
                candidates.append({
                    "kind": "current_focus",
                    "title": clean[:80],
                    "detail": "来自当前学习重心（current_focus）",
                    "ref_id": f"focus:{idx}",
                })

    # 去重
    picked: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in candidates:
        key = (item["kind"], item["ref_id"])
        if key in seen:
            continue
        seen.add(key)
        picked.append(item)
    return picked
