"""差旅扩展（D38 / D58，D83 从网关搬出来）：/trip 命令、travel_plan / travel_revise 工具、预览卡、早晚报段落、出发提醒。

trips.py 是行程本身（解析、预览、存储、提醒时机），travel.py 是差旅 agent，travel_sources.py + mcp_client.py 是只读数据源。
"""
import logging
from datetime import datetime
from functools import partial

from ...personal.clock import fmt_time
from ...personal.ext import Action, Tool, ToolError, empty, params, sub
from ..life.api import calendar_texts, calendar_urls
from . import trips
from .mcp_client import load_specs
from .travel import TravelPlanner, extract_prefs, tier_from_text
from .travel_sources import TravelSources

log = logging.getLogger("myagent.trips")


def register(orbit):
    t = Travel(orbit)
    orbit.action(Action("trip_show", "查看行程：不给 trip_id 列出进行中的行程；给了就显示那份行程草稿和已关联的账。",
                        t.trip_show, params([], trip_id="string"), "/trip",
                        lambda arg: empty(arg) if not arg.strip() else sub("list", build=lambda r: {})(arg), read_only=True))
    # 主 agent 只拿到这两个工具，差旅 agent 和它的查询工具不直接暴露（D58）。只出预览，存不存由用户点，所以不用审批
    orbit.tool(Tool("travel_plan", "用户说要出差 / 出行（什么时候去哪里待多久，可带出发地、预算、偏好）时，交给差旅 agent 查车次、"
                    "天气、景点、酒店后排逐日行程，返回预览。只做规划，不订票、不付款。request 传用户的原话。",
                    params(["request"], request="string"), t.travel_plan), auto=True, space="life")
    orbit.tool(Tool("travel_revise", "用户想改一份行程（换车次、加景点、改天数、压预算……）时用。trip_id 是预览 id 或已确认的行程 id"
                    "（trip_show 能列出），feedback 传用户的修改意见原话。返回新的预览，确认仍由用户做。",
                    params(["trip_id", "feedback"], trip_id="string", feedback="string"), t.travel_revise), auto=True, space="life")
    orbit.command("/trip", t.command)
    orbit.card("trip_preview", t.on_card)
    orbit.on("morning", t.morning)
    orbit.on("evening", lambda: trips.evening_section(orbit.store, orbit.clock))
    orbit.on("urgent", t.urgent)
    orbit.on("home", t.home)
    orbit.on("ledger_link", lambda ts: trips.trip_for_date(orbit.store, ts, orbit.clock.now().tzinfo))


def _hint(pid: str) -> str:
    return f"\n\n发 `/trip confirm {pid}` 存为行程，或 `/trip discard {pid}` 丢弃。"


class Travel:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock, self.memory = orbit, orbit.store, orbit.clock, orbit.memory
        # 数据源默认是 12306 MCP + Open-Meteo + OSM；差旅 agent 要调工具，用主模型（D58）
        self.planner = TravelPlanner(orbit.opts.get("llm") or orbit.llm,
                                     orbit.opts.get("sources") or TravelSources.default(orbit.home, load_specs(orbit.home / "mcp.toml")),
                                     orbit.home, orbit.clock, on_event=orbit.emit)

    # ---------------- 规划 ----------------
    async def _context(self, p: dict) -> tuple[list[dict], list[dict]]:
        """日历冲突（给预览卡，带标题）和忙碌时段（给差旅 agent，只有时间，不变量 7）。"""
        conflicts: list[dict] = []
        if calendar_urls(self.orbit):
            try:
                texts = await calendar_texts(self.orbit)
                conflicts = trips.calendar_conflicts(texts, p["start"], p["days"], self.clock.now().tzinfo)
                p["calendar_checked"] = True
            except Exception as e:   # 日历挂了不影响出草稿（落后时先砍的就是冲突检查）
                log.warning("行程冲突检查读取日历失败：%r", e)
                p["calendar_error"] = type(e).__name__
        busy = [{"date": c["date"], "start": c["time"].split("–")[0], "end": c["time"].split("–")[1]}
                for c in conflicts if not c["all_day"]]
        return conflicts, busy

    async def plan_trip(self, text: str) -> dict:
        """/trip 和 travel_plan 工具共用：解析 → （补参数）→ 出预览。查到的数据和差旅 agent 的对话都随时存着，
        网关断过的话（D97），重启后从那里接着排，不重新查。"""
        if saved := self.orbit.saved_step():
            return await self.draft(trips.restore(saved["params"]), saved["prefs"], saved=True)
        today = self.clock.now().date()
        p = trips.parse_request(text, today)
        if p["missing"]:
            p = await trips.fill_params(self.memory.llm, text, today, p)
        p = trips.validate(p, today)
        p["origin"] = p.get("origin") or self.orbit.setting("PA_HOME_CITY") or None
        p["hotel_tier"] = tier_from_text(text)          # 住宿档次只决定参考价区间，没提就用默认档（D58 ⑬）
        return await self.draft(p, extract_prefs(text))

    async def draft(self, p: dict, prefs: list[str], *, replaces: str | None = None, saved: bool = False) -> dict:
        """参数齐了：日历冲突 → 差旅 agent（D58）→ 预览。不落任务。社交邀约也走这里（api.plan_visit）。"""
        conflicts, busy = await self._context(p)
        if meet := p.get("meet"):       # 撞上的安排用户已经决定让路了：见面结束之前的都不算忙，不然返程车也排不进去
            busy = [b for b in busy if p["days"] > 1 and (b["date"], b["start"]) >= (meet["date"], meet["end"] or meet["start"])]
        overlaps = trips.overlapping_trips(self.store, p["start"], p["end"], exclude=replaces)
        if not saved:
            try:   # 只看生活和通用里的偏好（D40 / D78）
                hits = await self.memory.retriever.search(f"出行 交通 住宿 偏好 {p['place']}", k=5, kinds=("fact",),
                                                          spaces=("life", "global"), log=False,
                                                          min_relevance=self.memory.min_relevance)
                prefs += [h.text for h in hits]
            except Exception as e:
                log.warning("行程偏好检索失败：%r", e)
            p["plan_id"] = trips.new_preview_id()          # 差旅会话 PA_HOME/trips/<plan_id>.jsonl，后面修改都接着它
            self.orbit.save_step(params=trips.serialize(p), prefs=prefs)
        pid = p["plan_id"]
        res = await self.planner.plan(p, pid, busy=busy, prefs=prefs)
        markdown = trips.render_markdown(p, conflicts, overlaps, res["body"])
        return trips.save_preview(self.store, p, markdown, pid=pid, replaces=replaces)

    async def revise_trip(self, trip_id: str, feedback: str) -> dict:
        """改行程：trip_id 可以是待确认的预览，也可以是已确认的行程。日期 / 天数变了先由代码重新解析。断过的接着改（同 plan_trip）。"""
        saved = self.orbit.saved_step()
        store, trip_id = self.store, trip_id.strip()
        replaces = None
        payload = store.kv_get(f"trip_preview:{trip_id}")
        if payload:
            params_ = payload["params"]
            replaces = payload.get("replaces")
        else:
            t = trips.get_trip(store, trip_id, "行程或预览")
            params_, replaces = dict(t["constraints"]), t["id"]
        if not params_.get("plan_id"):
            raise ValueError("这份行程是 D58 之前生成的，没有差旅会话可以接着改；请重新 /trip 规划")
        today = self.clock.now().date()
        if saved:
            p = trips.restore(saved["params"])
        else:
            p = trips.validate(trips.revise_params(trips.restore({**params_, "notes": []}), feedback, today), today)
            p["hotel_tier"] = tier_from_text(feedback) or p.get("hotel_tier")
            p.pop("meet", None)             # 改行程时以用户这次说的为准，不再拿原来约好的时间卡它
            self.orbit.save_step(params=trips.serialize(p), since=self.planner.said(p["plan_id"]))
        conflicts, busy = await self._context(p)
        overlaps = trips.overlapping_trips(store, p["start"], p["end"], exclude=replaces)
        res = await self.planner.revise(p["plan_id"], p, feedback, busy=busy, since=saved.get("since"))
        markdown = trips.render_markdown(p, conflicts, overlaps, res["body"])
        if payload and payload.get("status") == "pending":
            trips.discard_preview(store, trip_id)      # 旧预览作废，只留最新的一份
        return trips.save_preview(store, p, markdown, replaces=replaces)

    # ---------------- 给模型的工具 ----------------
    def trip_show(self, trip_id: str = "") -> str:
        if not trip_id:
            return trips.list_trips_text(self.store)
        try:
            return trips.hide_titles(trips.format_trip(self.store, self.orbit.home, trips.get_trip(self.store, trip_id)))
        except ValueError as e:
            raise ToolError(f"{e}。")

    async def travel_plan(self, request: str) -> str:
        return await self._for_model(self.plan_trip(request))

    async def travel_revise(self, trip_id: str, feedback: str) -> str:
        return await self._for_model(self.revise_trip(trip_id, feedback))

    async def _for_model(self, making) -> str:
        """卡片发出去了就只给主 agent 一段摘要，免得它把四五千字的行程再逐字复述一遍（慢、费 token，飞书上还会发两遍）。"""
        try:
            res = await making
        except ValueError as e:
            raise ToolError(str(e))
        tail = (f"[预览 {res['preview_id']}：请用户发 `/trip confirm {res['preview_id']}` 确认存为行程，"
                "或 `/trip discard` 丢弃；想改就用 travel_revise。不要替用户确认。]")
        shown, text = await self.show_card(res), trips.hide_titles(res["markdown"])
        if shown:
            return (text[:1500] + "\n…\n\n[完整行程预览卡会跟在这条回复后面发给用户，回复里只需概括要点、提醒没查到的信息，"
                    "不要重复全文。]\n" + tail)
        return text[:6000] + "\n\n" + tail

    # ---------------- 命令与卡片 ----------------
    async def show_card(self, res: dict, channel: str | None = None) -> bool:
        return await self.orbit.show_card(res["card"], res["markdown"] + _hint(res["preview_id"]), channel=channel)

    async def command(self, arg: str, channel: str | None = None) -> str:
        """/trip 里除了列表以外的部分（列表是 trip_show 那个 Action）。show 也在这里：用户自己看，带日历标题。"""
        store = self.store
        verb, _, rest = arg.partition(" ")
        rest = rest.strip()
        try:
            if verb == "show" and rest:
                return trips.format_trip(store, self.orbit.home, trips.get_trip(store, rest))
            if verb == "confirm" and rest:
                t = trips.commit_preview(store, self.clock, self.orbit.home, rest)
                return (f"已存为行程 `{t['id']}`：{t['goal']}。出发前一天早报会提醒；"
                        f"行程期间的账会自动关联。看草稿：/trip show {t['id']}")
            if verb == "discard" and rest:
                return "已丢弃这份行程预览。" if trips.discard_preview(store, rest) else f"找不到待确认的预览 {rest}。"
            if verb in ("done", "cancel") and rest:
                t = trips.finish_trip(store, self.clock, rest, "done" if verb == "done" else "closed")
                return f"行程 {t['id']} 已{'结束' if verb == 'done' else '取消'}。"
            if verb == "revise":
                tid, _, feedback = rest.partition(" ")
                if not tid or not feedback.strip():
                    return "用法：/trip revise <预览或行程 id> 修改意见"
                res = await self.revise_trip(tid, feedback.strip())
            else:
                res = await self.plan_trip(arg)
        except ValueError as e:
            return str(e)
        hint = _hint(res["preview_id"])
        if channel and await self.show_card(res, channel):   # 有卡片的渠道：草稿在卡片里，回复只留操作提示，免得发两遍
            return f"行程预览已发出（{res['preview_id']}）。" + hint.strip()
        return res["markdown"] + hint

    def on_card(self, value: dict) -> dict | None:
        pid = str(value.get("preview_id") or "")
        if value.get("action") != "accept":
            return {"discarded": trips.discard_preview(self.store, pid)}
        try:
            t = trips.commit_preview(self.store, self.clock, self.orbit.home, pid)
        except ValueError:
            return None
        return {"text": f"已存为行程 {t['id']}：{t['goal']}", "id": t["id"]}

    # ---------------- 早报、紧急提醒、首页 ----------------
    def morning(self) -> str | None:
        lines = trips.brief_lines(self.store, self.clock)
        return "**🧳 出行**\n" + "\n".join(lines) if lines else None

    def urgent(self) -> list[dict]:
        return [{"text": f"🧳 出发提醒：{t['goal']}，{fmt_time(t['deadline'])} 出发。"
                         f"草稿见 `/trip show {t['id']}`（车次等未核实，出发前确认）",
                 "source": "trip", "sent": partial(self.store.kv_set, f"trip_alerted:{t['id']}", True)} for t in trips.due_departures(self.store, self.clock)]

    def home(self) -> list[dict]:
        now = self.clock.time()
        nxt = min((t for t in trips.trips_in(self.store) if (t.get("deadline") or 0) >= now),
                  key=lambda t: t["deadline"], default=None)
        return [{"space": "life", "icon": "travel", "ts": nxt["deadline"], "text": nxt["goal"], "page": "tasks"}] if nxt else []
