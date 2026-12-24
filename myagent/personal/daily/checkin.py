"""晚间打卡与睡前复盘/复习汇总（W3 · D12 / D31）。

- 每天 21:30 固定发送（合并到两条固定主动消息预算中）；
- 对照早报里的 1–3 项今日计划询问完成度与卡点；
- 并入搁置超过 7 天的疑问确认（继续 / 改期 / 关闭）与到期复习提示（最多 3 题）。
"""
import logging
from datetime import time

from ..clock import fmt_time
from ..vault.mastery import select_review_questions
from ..vault.quiz import evening_entry
from ..vault.playbooks import list_promotable_playbooks
from ..vault.questions import list_shelved_questions
from ..tasks import evening_section
from ..vault.spots import list_spot_candidates

log = logging.getLogger("myagent.daily.checkin")


async def compose_evening_checkin(store, llm, clock) -> dict:
    """组装晚间打卡消息，引用早报计划、待办完成情况、搁置疑问与到期复习。"""
    now_dt = clock.now()
    now = now_dt.timestamp()
    today_str = now_dt.strftime("%Y-%m-%d")
    day_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    morning = store.get_brief(today_str, "morning")
    plan_items: list[dict] = []
    if morning:
        if isinstance(morning.get("plan"), list):
            plan_items = morning["plan"]
        elif isinstance(morning.get("items"), dict):
            plan_items = morning["items"].get("plan", [])

    fb_today = store.db.execute(
        "SELECT action, COUNT(*) AS cnt FROM feedback WHERE ts >= ? GROUP BY action",
        (day_start,),
    ).fetchall()
    fb_summary = {r["action"]: r["cnt"] for r in fb_today}

    # 搁置 >7 天的疑问
    shelved = list_shelved_questions(store, clock, min_days=7.0)[:3]

    # 到期复习的 spot（最多 3 题）
    due_spots = select_review_questions(store, clock, limit=3)

    # 候选概念收件箱（Review Inbox：经用户 /沉淀 确认后才会进入复习池）
    spot_candidates = list_spot_candidates(store)[:3]

    # 后台检测到的复盘提议 & skill 修订提议（并入晚间消息，不占额外主动配额）
    review_candidates = store.kv_get("pending_review_candidates", []) or []
    skill_revisions = [p for p in (store.kv_get("skill_revision_proposals", []) or []) if p.get("status") == "open"]
    # D49：达到升级门槛的 playbook 只在这里提一句，生成 SKILL.md 必须由用户发 /skill propose
    promotable = list_promotable_playbooks(store)[:2]

    # 未来 24h 内截止日
    soon_reminders = [
        r for r in store.list_reminders(status="open")
        if now <= float(r["due_at"]) <= now + 24 * 3600
    ]

    sections: list[str] = [f"### 🌙 晚间打卡 · {today_str}"]

    if plan_items:
        lines = ["**📋 今日早报计划回顾**"]
        for i, p in enumerate(plan_items, 1):
            lines.append(f"{i}. {p['title']}")
        lines.append("这几件事今天推进得怎么样？哪里卡住了可以告诉我（直接回复会进入复盘/掌握度证据）。")
        sections.append("\n".join(lines))
    else:
        sections.append("**📋 今日打卡**\n今天在忙什么、有哪些收获或卡点？直接回复我就好。")

    if fb_summary:
        parts = [f"{k}×{v}" for k, v in sorted(fb_summary.items())]
        sections.append("**📊 今日情报反馈**\n" + "、".join(parts))

    # D67 ⑥：不再贴模板题，改成 /测验 的入口（一题一题问、能要提示）；D68 ④：误解只报数量
    review = evening_entry(store, clock, due_spots)
    if review:
        sections.append(review + ("\n（某个概念不需要复习，发 `/graph rm 概念名` 永久移除）" if due_spots else ""))

    if spot_candidates:
        c_list = " · ".join(f"`{c}`" for c in spot_candidates)
        sections.append(
            "**💡 可沉淀的候选概念（确认后才会进入复习池）**\n"
            f"- {c_list}\n"
            "发 `/沉淀 概念名` 纳入复习池，或 `/graph rm 概念名` 永久忽略。"
        )

    if shelved:
        lines = ["**❓ 搁置超过 7 天的疑问（请决定继续、改期还是关闭）**"]
        for q in shelved:
            lines.append(f"- {q['text']}")
        sections.append("\n".join(lines))

    if review_candidates:
        lines = ["**📝 值得 /复盘 的经验候选**"]
        for cand in review_candidates[:2]:
            lines.append(f"- 要不要复盘一下：{cand}？（发送 `/复盘 主题` 开始）")
        sections.append("\n".join(lines))

    if promotable:
        lines = ["**⬆️ 可以升级成 Skill 的 Playbook**"]
        for pb in promotable:
            lines.append(f"- 「{pb['title']}」已复用 {pb['uses']} 次、{pb['helpful']} 次有用（发送 `/skill propose {pb['id']}` 生成待审批草稿）")
        sections.append("\n".join(lines))

    if skill_revisions:
        lines = ["**🔧 Skill 修订提议**"]
        for rev in skill_revisions[:2]:
            lines.append(f"- Skill「{rev['skill']}」上次执行出错：{rev['error']}")
        sections.append("\n".join(lines))

    # D73 ⑭：学习目标每天的量超过上限 / 过了截止日，问延期、缩范围还是加量
    try:
        from ..learning import evening_section as goal_section
        goal_ask = goal_section(store, clock)
    except Exception as e:
        log.warning("learning goal evening section failed: %r", e)
        goal_ask = None
    if goal_ask:
        sections.append(goal_ask)

    # D81 ⑪：之前判断时写的预测到期了，问对不对；成绩够好时提一次可以放权
    from .. import judgment_record
    try:
        judged = judgment_record.evening_items(store, clock)
        judged_ask = judgment_record.evening_section(judged)
    except Exception as e:
        log.warning("judgment evening section failed: %r", e)
        judged, judged_ask = {"predictions": [], "relax": []}, None
    if judged_ask:
        sections.append(judged_ask)

    # D41：TTL 到期的任务只问不删
    task_section = evening_section(store, clock, clock.now().tzinfo)
    if task_section:
        sections.append(task_section)
    # D38：出差回来问一次要不要记账 / 复盘
    try:
        from ..life.trips import evening_section as trip_section
        back = trip_section(store, clock)
    except Exception as e:
        log.warning("trip evening section failed: %r", e)
        back = None
    if back:
        sections.append(back)

    if soon_reminders:
        lines = ["**⏰ 24 小时内截止提醒**"]
        for r in soon_reminders:
            lines.append(f"- {r['text']}（{fmt_time(float(r['due_at']))}）")
        sections.append("\n".join(lines))

    # 让模型补一句简短的晚间追问（若失败或返 JSON 则不附带，保持确定性内容完整）
    if llm is not None and plan_items:
        prompt = (
            "你是个人学习助理，正在发晚间打卡消息。根据今天早报计划，用一句简短真诚的话询问完成度与卡点（不超过 60 字）。\n"
            + "\n".join(f"- {p['title']}" for p in plan_items)
        )
        try:
            tail = (await llm.complete([{"role": "user", "content": prompt}])).strip()
            if tail and not tail.startswith("{") and len(tail) <= 200:
                sections.append(tail)
        except Exception as e:
            log.warning("checkin closing generation failed: %r", e)

    text = "\n\n".join(sections)
    return {
        "date": today_str,
        "text": text,
        "items": {
            "plan": plan_items,
            "shelved_questions": shelved,
            "due_spots": due_spots,
            "spot_candidates": spot_candidates,
        },
        "judgments": judged,
    }
