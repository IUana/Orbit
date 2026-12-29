"""晚间打卡骨架（W3 · D12 / D83）：每天 21:30 固定一条，占两条固定主动消息之一。

底座自己只有四段：回顾早报里的今日计划、问一句重点清单（jobs 交进来）、老没守住的规则、结尾一句追问；到期复习、判断对账、截止日这些由扩展交上来。
"""
import logging

from .. import rule_watch, rules
from ..cards import card, md
from ..ext import Section
from .brief import assemble, look_over, one_line

log = logging.getLogger("myagent.daily.checkin")
# 顺序：10 计划回顾 · 20 论文反馈 · 30–50 学习 · 60 判断 · 70 任务 · 80 重点清单 · 90 老没守住的规则 · 100 其他扩展 · 110 截止日 · 最后一句追问
REVIEW, BROKEN, CLOSING = 10, 90, 1000


async def compose_evening(host, store, llm, clock, *, own=(), look=None) -> dict:
    today = clock.now().strftime("%Y-%m-%d")
    plan = (store.get_brief(today, "morning") or {}).get("plan") or []

    def review():
        if not plan:
            return Section("**📋 今日打卡**\n今天在忙什么、有哪些收获或卡点？直接回复我就好。", record={"plan": []})
        lines = ["**📋 今日早报计划回顾**", *(f"{i}. {p['title']}" for i, p in enumerate(plan, 1)),
                 "这几件事今天推进得怎么样？哪里卡住了可以告诉我（直接回复会进入复盘/掌握度证据）。"]
        return Section("\n".join(lines), record={"plan": plan})

    asked = []          # 结尾那句追问要留在最后，例行检查补的话插在它前面

    async def closing():
        if plan and llm is not None:
            asked.append(await one_line(llm, "你是个人学习助理，正在发晚间打卡消息。根据今天早报计划，用一句简短真诚的话询问完成度与卡点（不超过 60 字）。\n"
                                  + "\n".join(f"- {p['title']}" for p in plan) + rules.for_writing(store, "reply", "brief"), limit=200))
            return asked[0]

    got = await host.gather("evening", own=[(REVIEW, review), (BROKEN, lambda: rule_watch.evening(store, clock)), (CLOSING, closing), *own])
    header = f"### 🌙 晚间打卡 · {today}"
    msg = assemble(header, await look_over(header, got, look, len(got) - 1 if any(asked) else None))
    return {"date": today, **msg, "card": card("晚间消息", [md(msg["text"]), *msg["elements"]]) if msg["elements"] else None}

