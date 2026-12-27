"""选完以后的事：拟一段回复 → 对方答应了 → 外地的排行程、撞上的原有安排逐件处理。没办完的由 before.py 在早晚报里提。

规矩：Orbit 不替用户发消息、不退票；行程只出预览，用户确认才存。
会进会话的话（工具结果、晚间消息、后台发的消息）不带日历标题，带标题的只写在卡片和斜杠命令的回复里。
"""
import asyncio
import logging
from datetime import date, datetime, time, timedelta

from ...personal.cards import button, card
from ...personal.ext import ToolError
from ...progress import report_progress
from ..travel.api import discard_preview, home_city, of_plan, pending_of, plan_visit, preview_card
from . import compare, reply, todo, view
from .intake import LOCAL
from .way import EDGE

log = logging.getLogger("myagent.invites")
STOPPED, FAILED, RUNNING = "停下了", "没排出来", "正在排"


class Follow:
    def __init__(self, orbit, book):
        self.orbit, self.book, self.store, self.clock = orbit, book, orbit.store, orbit.clock
        self.running: dict[int, asyncio.Task] = {}               # 在后台排行程的；重启就没了，由 recover 收拾

    # ---------------- 发出去 ----------------
    async def present(self, made: tuple[dict, str], safe: str, channel: str | None) -> bool:
        """发卡片；卡片发不出去（窗口关了）就发一句话，那句会进会话，所以用不带标题的。"""
        if await self.orbit.show_card(*made, channel=channel):
            return True
        await self.orbit.tell(safe, "invite", keep=True, not_memory=True)
        return False

    # ---------------- 回复草稿 ----------------
    def reply_card(self, inv: dict, *, why: bool = False) -> tuple[dict, str]:
        x, waiting, id_ = reply.blocker(inv), inv["stage"] == "waiting", inv["id"]
        lines = [reply.draft(inv, why=why), ""]
        if x and not why:
            lines.append(f"没写具体原因。其实是因为{x['text']}（{x['basis']}）。")
        lines.append("我不会替你发，复制过去改成你的口气就行。" + ("对方答应了、想改时间，回来说一声。" if waiting else ""))
        value = {"kind": "invite_reply", "invite_id": id_, "rev": inv["rev"]}
        buttons = [button("对方答应了", "primary", **value, action="agreed")] if waiting else []
        if x and not why:
            buttons.append(button("把原因写上", **value, action="why"))
        if waiting:
            buttons.append(button("不约了", **value, action="drop"))
        title, text = f"可以这样回{inv['who'] or '对方'}", "\n".join(lines)
        hint = f"对方答应了就发 `/邀约 {id_} 答应了`" if waiting else ""
        hint += ("；" if hint else "") + f"要写原因发 `/邀约 {id_} 回复 写原因`" if x and not why else ""
        return card(title, text, *buttons), f"**{title}**\n\n{text}" + (f"\n\n{hint}。" if hint else "")

    def safe_reply(self, inv: dict) -> str:
        return f"回复拟好了：{reply.draft(inv)}\n（我不会替你发。对方答应了就告诉我。）"

    # ---------------- 对方答应了 ----------------
    def agree(self, inv: dict) -> dict:
        """等朋友回话 → 已定，把要交代的原有安排列出来。"""
        if inv["stage"] != "waiting":
            raise ToolError(f"邀约 #{inv['id']} 现在是“{inv['label']}”，" + ("还没选去不去，先在卡片上选。" if inv["stage"] in ("asking", "deciding") else "不用再确认。"))
        d = inv["data"]
        todos = todo.build(d["picked"], d.get("handled") or ())
        again = any(t["acts"] is None for t in todos) or self.away(inv)          # 还有要他拿主意的：安排怎么处理、行程行不行
        self.book.save(inv["id"], stage="settled", data={**d, "todos": todos, "asks": d.get("asks", 1) + again})
        return self.book.get(inv["id"])

    def away(self, inv: dict) -> bool:
        """要不要排行程：去外地的才要。"""
        return inv["data"]["eff"]["city"] not in (home_city(self.orbit), LOCAL)

    def trip(self, inv: dict) -> dict | None:
        return of_plan(self.store, inv["data"].get("plans") or [])

    def settled_text(self, inv: dict) -> str:
        p, n = inv["data"]["picked"], sum(x["acts"] is None for x in inv["data"]["todos"])
        out = f"定下来了：{view.headline(inv)}，{compare.hm(p['start'])} 见。"
        if n:
            out += f"原来有 {n} 件安排要交代，一件一张卡片。"
        if self.away(inv):
            out += f"正在排行程，大约一两分钟，好了发给你确认；不想等就发 `/邀约 {inv['id']} 停`。"
        return out

    def start(self, inv: dict, channel: str | None):
        """用户点了按钮或敲了命令：后面的在后台做，不占着对话。"""
        async def run():
            await self.ask_todos(inv, channel)
            if self.away(inv):
                await self.plan(inv, channel, live=False)
        self._spawn(inv["id"], run())

    def replan(self, inv: dict, channel: str | None):
        self._spawn(inv["id"], self.plan(inv, channel, live=False))

    def _spawn(self, id_: int, coro):
        self.stop(id_)
        task = self.running[id_] = self.orbit.spawn(coro, name=f"invite:{id_}")
        task.add_done_callback(lambda t: self.running.pop(id_) if self.running.get(id_) is t else None)

    def stop(self, id_: int) -> bool:
        task = self.running.pop(id_, None)
        return bool(task and not task.done() and task.cancel())

    # ---------------- 排行程 ----------------
    async def plan(self, inv: dict, channel: str | None, *, live: bool) -> str:
        """交给差旅 agent 排，出预览卡。→ 给模型的一句话。中途邀约又改了或取消了，这份就作废。"""
        id_, d = inv["id"], inv["data"]
        self.book.patch(id_, plan=RUNNING)
        old = self.trip(inv)
        try:
            with self.orbit.tracer.span("invite", "plan"):
                report_progress("正在排行程")
                res = await plan_visit(self.orbit, **self._visit(inv), replaces=old["id"] if old and old["status"] == "active" else None, live=live)
        except asyncio.CancelledError:
            self.book.patch(id_, plan=STOPPED)
            raise
        except Exception as e:                        # 原因可能带着外部内容，只记类型
            log.warning("invite trip planning failed: %s", type(e).__name__)
            self.book.patch(id_, plan=FAILED)
            said = f"邀约 #{id_} 的行程没排出来（{type(e).__name__}）。过会儿发 `/邀约 {id_} 行程` 再排一次。"
            if not live:
                await self.orbit.tell(said, "invite", keep=True, not_memory=True)
            return said
        now = self.book.get(id_)
        if now is None or now["stage"] != "settled" or now["rev"] != inv["rev"]:
            discard_preview(self.store, res["preview_id"])
            return "排到一半这条邀约又改了，这份行程作废。"
        if stale := pending_of(self.store, d.get("plans") or []):
            discard_preview(self.store, stale["preview_id"])
        self.book.patch(id_, plan="", plans=[*(d.get("plans") or []), res["preview_id"]])
        legs = "；".join(x[2:] for x in res["markdown"].splitlines() if x.startswith(("- 去程：", "- 返程：")))
        shown = await self.show_trip(res, id_, channel)
        return f"行程预览{'跟在你这条回复后面' if shown else f'发 `/邀约 {id_} 行程` 看'}，用户确认才算存下。{legs}"

    def _visit(self, inv: dict) -> dict:
        """约好的时间 → 差旅 agent 要的参数。用户选的时候看到的是几点出门、几点到家，车次就只在这个范围里挑（12-27 试的时候，
        它为了多逛一会儿把回程拖了四个小时）。朋友的原文里来的地点和事由不带过去，只说去见谁。"""
        d, p = inv["data"], inv["data"]["picked"]
        day, leave, home = date.fromisoformat(p["day"]), datetime.fromisoformat(p["leave"]), datetime.fromisoformat(p["home"])
        board = leave + timedelta(minutes=EDGE)
        back = p["start"] + int(p["hours"] * 60) + EDGE                   # 见完到上车
        latest = max(back + 90, (home - datetime.combine(day, time(0), tzinfo=home.tzinfo)) // timedelta(minutes=1) - EDGE)
        about = "" if d.get("pasted") else "，".join(x for x in (d["eff"]["place"], d["eff"]["matter"]) if x)
        return {"city": d["eff"]["city"], "start": day, "nights": p["nights"], "leave": leave.time().replace(second=0, microsecond=0),
                "purpose": f"见{inv['who'] or '朋友'}" + (f"（{about}）" if about else ""),
                "meet": {"date": p["day"], "start": compare.hm(p["start"]), "end": None if p["nights"] else compare.hm(back - EDGE),
                         "leave_after": f"{board:%H:%M}" if board.date() == day else "00:00", "arrive_by": compare.hm(p["start"] - EDGE)},
                "return_window": None if p["nights"] else (compare.hm(back), compare.hm(latest) if latest < 24 * 60 else "24:00")}

    async def show_trip(self, payload: dict, id_: int, channel: str | None) -> bool:
        pid = payload["preview_id"]
        text = payload["markdown"] + f"\n\n发 `/trip confirm {pid}` 存为行程，或 `/trip discard {pid}` 丢弃。"
        return await self.present((preview_card(payload), text), f"邀约 #{id_} 的行程排好了，发 `/邀约 {id_} 行程` 看预览。", channel)

    async def resend_trip(self, inv: dict, channel: str | None) -> str:
        """/邀约 3 行程：有没确认的预览就重发，不重新花钱排。"""
        if inv["stage"] != "settled":
            return f"邀约 #{inv['id']} 现在是“{inv['label']}”，对方答应了才排行程。"
        if not self.away(inv):
            return "在本地见面，不用排行程。"
        if inv["id"] in self.running:
            return "还在排，好了发给你。"
        if found := pending_of(self.store, inv["data"].get("plans") or []):
            if await self.orbit.show_card(preview_card(found), found["markdown"], channel=channel):
                return "行程预览在下面，确认了才存。"
            return found["markdown"] + f"\n\n发 `/trip confirm {found['preview_id']}` 存为行程。"
        if t := self.trip(inv):
            return f"行程已经存好了：{t['goal']}。看全文发 `/trip show {t['id']}`，要改就直接说。"
        self.replan(inv, channel)
        return f"开始排行程，大约一两分钟，好了发给你；要停就发 `/邀约 {inv['id']} 停`。"

    # ---------------- 原来的安排 ----------------
    def todo_card(self, inv: dict, n: int) -> tuple[dict, str]:
        """第 n 件：还没说怎么处理的问一句；说了的给出要用的东西。"""
        items = inv["data"]["todos"]
        x, id_ = items[n - 1], inv["id"]
        value = {"kind": "invite_todo", "invite_id": id_, "rev": inv["rev"], "n": n}
        if x["acts"] is None:
            title = "原来的安排怎么办" + (f"（{n}/{len(items)}）" if len(items) > 1 else "")
            text = f"你答应了去见{inv['who'] or '朋友'}，这件事会撞上：\n\n**{x['text']}**\n\n选了以后我拟好要说的话，或者列出退票费什么时候涨。"
            buttons = [button(f"要{todo.NOTIFY}", "primary", **value, action=todo.NOTIFY), button(f"要{todo.REFUND}", **value, action=todo.REFUND),
                       button(todo.IGNORE, **value, action=todo.IGNORE)]
            hint = f"发 `/邀约 {id_} 通知 {n}`、`/邀约 {id_} 退票 {n}` 或 `/邀约 {id_} 不管 {n}`。"
        else:
            title, parts = f"要办的：{x['text']}", []
            if x["acts"].get(todo.NOTIFY) is False:
                parts.append(f"**可以这样说**\n\n{reply.notice(x)}")
            if x["acts"].get(todo.REFUND) is False:
                parts.append(f"**退票**\n\n{todo.refund_text(x, self.clock.now())}")
            if x["kind"] == "trip":
                parts.append(f"这趟不去了的话，再发 `/trip cancel {x['ref']}` 把行程取消。")
            if x["kind"] == "invite":
                parts.append(f"那边说好了，再发 `/邀约 {x['ref']} 取消` 收起来。")
            text = "\n\n".join([*parts, "我不会替你发，也不会替你退票。没办完的，每天晚上提一句。"])
            buttons = [button("办好了", "primary", **value, action=todo.DONE), button("不用管了", **value, action=todo.IGNORE)]
            hint = f"办好了发 `/邀约 {id_} 办完 {n}`。"
        return card(title, text, *buttons), f"**{title}**\n\n{text}\n\n{hint}"

    async def ask_todos(self, inv: dict, channel: str | None) -> int:
        """还没说怎么处理的，一件一张卡片（本机渠道一张卡片只能点一次）。"""
        ns = [n for n, x in enumerate(inv["data"]["todos"], 1) if x["acts"] is None]
        for n in ns:
            await self.present(self.todo_card(inv, n), f"{inv['data']['todos'][n - 1]['model']}会撞上，怎么处理？发 `/邀约 {inv['id']}` 看。", channel)
        return len(ns)

    def act(self, inv: dict, n: int, action: str, depart: float | None = None) -> tuple[str, dict | None]:
        """处理第 n 件。→ (结果, 要接着发卡片的话是更新后的邀约)"""
        items = [dict(x) for x in inv["data"].get("todos") or []]
        if inv["stage"] != "settled" or not items:
            raise ToolError(f"邀约 #{inv['id']} 没有要处理的原有安排。")
        if not 1 <= n <= len(items):
            raise ToolError(f"第几件要在 1 到 {len(items)} 之间。")
        todo.apply(items[n - 1], action, depart)
        self.book.patch(inv["id"], todos=items)
        if action in (todo.NOTIFY, todo.REFUND):
            return ("要说的话拟好了。" if action == todo.NOTIFY else "退票费什么时候涨列好了。"), self.book.get(inv["id"])
        left = sum(map(todo.is_open, items))
        return ("好，记下办完了。" if action == todo.DONE else "好，这件不用管。") + (f"还有 {left} 件。" if left else "原来的安排都处理完了。"), None

    # ---------------- 查看、收起 ----------------
    def loose_ends(self, inv: dict) -> list[str]:
        """没办完的，写成半句。会进会话，不带日历标题。"""
        now, d = self.clock.now(), inv["data"]
        out = [todo.pending(x, now) for x in d.get("todos") or [] if todo.is_open(x)]
        if self.away(inv) and self.trip(inv) is None and inv["id"] not in self.running:
            waiting = pending_of(self.store, d.get("plans") or [])
            out.append(f"行程{'预览还没确认' if waiting else '还没排好'}（`/邀约 {inv['id']} 行程`）")
        return out

    def trip_state(self, inv: dict) -> str:
        """行程到哪一步了；不用排的是空的。"""
        if not self.away(inv):
            return ""
        if self.trip(inv):
            return "已存"
        if inv["id"] in self.running:
            return RUNNING
        return "预览还没确认" if pending_of(self.store, inv["data"].get("plans") or []) else inv["data"].get("plan") or "还没排"

    def detail(self, inv: dict) -> str:
        """/邀约 3：已定的那一条现在怎么样了。只给用户看，带标题。"""
        p = inv["data"]["picked"]
        lines = [f"{view.headline(inv)}：{inv['label']}，{compare.hm(p['start'])} 见。你选的是“{p['label']}”。"]
        if self.away(inv):
            t = self.trip(inv)
            lines.append(f"- 行程：{self.trip_state(inv)}" + (f"（`{t['id']}`）" if t else f"，发 `/邀约 {inv['id']} 行程`"))
        lines += [f"- {n}. {x['text']}：{todo.state(x)}" for n, x in enumerate(inv["data"].get("todos") or [], 1)]
        if any(map(todo.is_open, inv["data"].get("todos") or [])):
            lines.append(f"\n办完了发 `/邀约 {inv['id']} 办完 <第几件>`，或者直接说一声。")
        return "\n".join(lines)

    def left_behind(self, inv: dict) -> str:
        """取消或删掉一条已定的邀约：没确认的预览作废，已经存下的行程由用户决定。"""
        self.stop(inv["id"])
        plans = inv["data"].get("plans") or []
        if waiting := pending_of(self.store, plans):
            discard_preview(self.store, waiting["preview_id"])
        t = of_plan(self.store, plans)
        return f"行程 `{t['id']}` 还在，不去了就发 `/trip cancel {t['id']}`。" if t and t["status"] == "active" else ""

    def recover(self):
        """上次关机时行程正排到一半：改成“停下了”，晚间会提一句。"""
        for x in self.book.list("settled"):
            if x["data"].get("plan") == RUNNING and x["id"] not in self.running:
                self.book.patch(x["id"], plan=STOPPED)
