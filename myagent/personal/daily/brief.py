"""早报骨架（D12 / D83）：时间、条数、顺序和版面归底座，各段内容由扩展交上来。

底座自己只有三段：今日日程与待办（日历 + 扩展补的几行）、今日计划（代码从候选里按空闲时间挑，见 planner.py）、
夜间 /dream 的画像提议。少开一个扩展就只少它那一段；一段出错也只少那一段。
"""
import logging
from collections import defaultdict

from .. import cards, rules
from ..ext import Section
from ..memory.dream import format_dream_proposal, get_pending_dream
from .planner import plan_candidates, plan_capacity

# 早报里谁先谁后。空档留给扩展：10 目标告警 · 30 论文 · 40 目标周报 · 70 记账 · 100 其他扩展
AGENDA, PLAN, DREAM = 20, 60, 1000
log = logging.getLogger("myagent.daily")


def assemble(header: str, got: list) -> dict:
    """各段拼成一条消息：text 正文、elements 跟在正文后面的按钮、items 存进 briefs 的条目、sent 真的发出去后要调用的。"""
    parts = [x if isinstance(x, Section) else Section(str(x)) for x in got]
    items = defaultdict(list)
    for p in parts:
        for k, rows in p.record.items():
            items[k] += rows
    return {"text": "\n\n".join([header, *(p.text for p in parts if p.text)]), "items": dict(items),
            "elements": [e for p in parts for e in p.elements], "sent": [p.sent for p in parts if p.sent]}


async def look_over(header: str, got: list, look, at: int | None = None) -> list:
    """例行检查（D89）：看过写好的正文再说话，免得重复；有要补的就加一段，at 是插在哪。"""
    more = await look(assemble(header, got)["text"]) if look else None
    return got[:at] + [more] + got[at:] if more and at is not None else got + [more] if more else got


async def compose_morning(host, store, llm, clock, *, cal_info: dict, own=(), look=None) -> dict:
    """host：扩展宿主（gateway.ext）。own：底座自己的几段，[(order, fn)]。look(正文) → 例行检查要补的一段，没有就 None。"""
    async def agenda():
        lines = ["**📅 今日日程与待办**"]
        for ev in cal_info.get("events") or []:
            t_range = "全天" if ev.get("all_day") else f"{ev['start'][11:16]}–{ev['end'][11:16]}"
            lines.append(f"- `{t_range}` {ev['title']}")
        if len(lines) == 1:
            lines.append("- 今日暂无日历日程。")
        lines.append(f"- 空闲时间：约 {cal_info.get('free_hours', 14.0)}h（最长连续 {cal_info.get('max_block_hours', 14.0)}h）")
        return "\n".join(lines + [x for more in await host.gather("agenda") for x in more])

    async def plan():      # 排在日程后面：邮件里新的截止日这时已经进了候选
        picked = rules.allowed(store, "brief", plan_candidates(host, store, clock))[:plan_capacity(cal_info)]
        prose = await _plan_prose(llm, picked, cal_info, rules.for_writing(store, "reply", "brief"))
        lines = [f"**🎯 今日计划（{len(picked)} 项）**", *([prose] if prose else []),
                 *(f"{i}. {p['title']} — {p['detail']}" for i, p in enumerate(picked, 1))]
        return Section("\n".join(lines), record={"plan": picked})

    today = clock.now().strftime("%Y-%m-%d")
    got = await host.gather("morning", own=[(AGENDA, agenda), (PLAN, plan), (DREAM, lambda: _dream(store)), *own])
    header = f"### 🌅 早报 · {today}"
    msg = assemble(header, await look_over(header, got, look))
    return {"date": today, **msg, "card": cards.card(f"早报 · {today}", [cards.md(msg["text"]), *msg["elements"]], template="blue")}


def _dream(store) -> Section | None:
    """搭便车展示夜间 /dream 的画像提议，不占额外的主动消息配额。"""
    p = get_pending_dream(store)
    if not p:
        return None
    text = format_dream_proposal(p, compact=True)
    value = {"kind": "dream_proposal", "proposal_id": p["id"]}
    press = [cards.button("采纳画像更新", "primary", **value, action="accept"), cards.button("暂不更新", **value, action="discard")]
    return Section(text, [{"tag": "hr"}, cards.md(text), cards.row(*(press if p["ops"] else [cards.button("知道了", **value, action="discard")]))])


async def _plan_prose(llm, picked: list[dict], cal_info: dict, ruled: str = "") -> str:
    """把代码挑好的 1–3 件事串成一句导语；写不出来就只有列表。"""
    if not picked:
        return "今天暂无特定待办，可按当前重心自由推进。"
    items = "\n".join(f"- [{p['kind']}] {p['title']}（{p['detail']}）" for p in picked)
    prompt = ("你是个人助理，正在写早报末尾的「今日计划」导语（仅 1-2 句温和具体的中文建议，不要增删任务）。\n"
              f"今日可用空闲时间约 {cal_info.get('free_hours', '未知')} 小时，系统选定的任务如下：\n{items}\n{ruled}")
    return await one_line(llm, prompt)


async def one_line(llm, prompt: str, limit: int | None = None) -> str:
    """让主模型写一句话；失败、返回 JSON 或太长就不要，确定性的内容不受影响。"""
    try:
        text = (await llm.complete([{"role": "user", "content": prompt}])).strip()
    except Exception as e:
        log.warning("早晚报的一句话没写成：%r", e)
        return ""
    return "" if text.startswith("{") or (limit and len(text) > limit) else text
