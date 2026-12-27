"""社交邀约（D85）：有人约见面，转述一句或贴上原文，就对照日程、目标和待办，带着几种选择和代价来问用户。

intake.py 把话读成字段（只照抄，日期由代码认）→ way.py 查路上时间 → compare.py 算冲突、代价和建议（不调模型）
→ view.py 写成卡片 → 用户点选，记进 book.py → follow.py 接着办：reply.py 拟回复，对方答应了排行程，todo.py 逐件处理撞上的安排
→ before.py 出发前重新核对日历和天气，写进早晚报。
边界：不代用户回复、不订票退票、不改日历。朋友的原文只进隔离分读器；用到它的那几句话不抽取长期记忆，
只把用户自己说的“谁在哪个学校、哪个城市”记下来。
"""
import asyncio
import logging
import re
from datetime import date, datetime, timedelta

from ...personal import goals
from ...personal.ext import Action, ToolError, empty, params
from ...personal.memory.text import check_verbatim, flat, squeeze
from ...personal.tasks import list_tasks
from ...progress import report_progress
from ..life.api import calendar_texts, calendar_urls, parse_ics
from ..travel.api import home_city, of_plan, overlapping_trips, sources
from . import compare, reply, todo, view, way
from .before import Before
from .book import OPEN, STAGES, Book
from .follow import Follow
from .intake import FIELDS, MEAL, RAW_CHARS, SCHOOL, Ask, cities_in, fill_defaults, find_city, is_local, merge, parse_clock, parse_day, read_pasted, verbatim

log = logging.getLogger("myagent.invites")
RECENT_TURNS = 6               # 工具参数只在最近几句用户原话里核对
FOLLOW_UP = {"waiting": 3 * 86400}          # 多久之内，接着说的话可能是在说这件事；等朋友回话的久一点
FOLLOW_UP_DAY = 86400
WHAT = {"when": "哪天", "time": "几点", "length": "多久", "city": "城市", "place": "地点", "who": "谁"}
TODO_VERBS = {"通知": todo.NOTIFY, "退票": todo.REFUND, "不管": todo.IGNORE, "办完": todo.DONE}
_ONE = re.compile(rf"#?(\d{{1,6}})(?:\s+(选|改|删除|去|婉拒|答应了|回复|行程|停|漏了|{'|'.join(TODO_VERBS)})(?:\s+(.*))?)?", re.S)

CHECK_DOC = (
    "用户说有人约他线下见面（“小林问我下周五去不去他学校玩”“周六有人约吃饭，去不去好”）时马上调，不要先追问：对照日程、目标、待办和路上时间，"
    "给出几种带代价的选择和一条建议，用户在卡片上选。when / time / length / city / place / who 逐字照抄用户的原话，不要换算日期，没说的不填。"
    "用户补充或改动已有的邀约（“改成下午到”“他在杭州”）时带上 invite_id，只填这次新说的。只是闲聊别人的安排、或者用户自己要出差旅游，不要用它。")


def register(orbit):
    v = Invites(orbit)
    text = {"type": "string"}
    # 会改的只有邀约自己的表，可以取消，所以不用审批。那一轮不抽取长期记忆：这次的行踪只留在邀约里
    orbit.action(Action("invite_check", CHECK_DOC, v.check, params(
        [], who={**text, "description": "谁约的"}, when={**text, "description": "哪天，照抄原话：下周五"}, time={**text, "description": "几点或上午下午，照抄"},
        length={**text, "description": "待多久、几天，照抄"}, city={**text, "description": "城市。用户没说但说了校名时，可以填那所学校所在的城市"},
        place={**text, "description": "地点，照抄：他学校、浙江大学"}, matter={**text, "description": "见面做什么，不超过 10 个字"},
        friend_place={"type": "boolean", "description": "地点是对方自己的学校或住处时填 true"}, invite_id="integer"), auto=True),
        space="life", not_memory=True)
    orbit.action(Action("invite_list", "列出还没办完的邀约：编号、谁、哪天、在哪、到哪一步了。", v.listing, params([]), "/邀约", empty, read_only=True))
    orbit.action(Action("invite_cancel", "用户说这次不约了、取消了，或者对方来不了时用：把这条邀约收起来。不会通知对方。", v.cancel,
                        params(["invite_id"], invite_id="integer"), "/邀约", _parse_cancel, auto=True), space="life", not_memory=True)
    orbit.action(Action("invite_agreed", "用户说对方答应了、说定了的时候用：外地的开始排行程，撞上的原有安排逐件问怎么处理。quote 照抄用户说对方答应的那句。"
                        "对方要换时间、换地方时不要用它，用 invite_check 带上 invite_id 重算。不知道编号先 invite_list。",
                        v.agreed, params(["invite_id", "quote"], invite_id="integer", quote="string"), tool_guard=v.guard_agreed, auto=True),
                 space="life", not_memory=True)
    orbit.action(Action("invite_reply", "要看或改怎么回对方时用：给出拟好的回复，你可以按用户要的口气改写。why 填 true：用户要求写明原因，写好的那份只在卡片上。",
                        v.reply_draft, params(["invite_id"], invite_id="integer", why="boolean"), auto=True), space="life", not_memory=True)
    orbit.action(Action("invite_todo", "处理邀约撞上的原有安排：用户说某一件要通知、要退票、不用管、已经办完了时用。item 是第几件。"
                        "用户说了票是几点开的，depart 照抄原话（“1 月 1 日 8 点半”“8:30”）。",
                        v.todo_act, params(["invite_id", "item", "action"], invite_id="integer", item="integer", depart="string",
                                           action={**text, "enum": [todo.NOTIFY, todo.REFUND, todo.IGNORE, todo.DONE]}), auto=True),
                 space="life", not_memory=True)
    orbit.command("/邀约", v.command)
    orbit.card("invite", v.on_card)
    orbit.card("invite_reply", v.on_reply)
    orbit.card("invite_todo", v.on_todo)
    orbit.on("turn_start", v.turn_start)
    orbit.on("agenda", v.before.agenda)
    orbit.on("morning", v.before.morning, order=25)
    orbit.on("evening", v.before.evening, order=72)
    orbit.on("urgent", v.before.urgent, order=110)
    orbit.on("page", v.page)
    orbit.request(("invite_update",), v.page_request)
    orbit.on("startup", v.startup)


def _parse_cancel(arg: str) -> dict | None:
    m = re.fullmatch(r"#?(\d{1,6})\s+取消", arg.strip())
    return {"invite_id": int(m[1])} if m else None


class Invites:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock = orbit, orbit.store, orbit.clock
        self.book = Book(orbit.store, orbit.clock)
        self.sources = sources(orbit)
        self.follow = Follow(orbit, self.book)
        self.before = Before(self)

    @property
    def tz(self):
        return self.clock.now().tzinfo

    def _get(self, invite_id: int) -> dict:
        inv = self.book.get(invite_id)
        if inv is None:
            raise ToolError(f"没有编号 {invite_id} 的邀约。用 invite_list 或 /邀约 看有哪些。")
        return inv

    # ---------------- 三个入口：模型的工具、贴原文、改一条 ----------------
    async def check(self, invite_id: int = 0, friend_place: bool = False, **said) -> str:
        """用户转述的。只认最近几句用户原话里真有的字；城市例外：说了校名的，可以由模型按校名填，卡片上标假设。"""
        turns = [t["text"] for t in self.orbit.session.user_turns()][-RECENT_TURNS:]
        got, bad = verbatim({k: said.get(k) for k in FIELDS}, turns)
        if "when" in bad:
            raise ToolError("when 要逐字照抄用户的原话（比如“下周五”），不要换算成日期。照原话再调一次。")
        inv = self._get(invite_id) if invite_id else None
        ask = merge(Ask.load(inv["data"]["ask"]) if inv else Ask(), got, self.clock.now().date())
        if inv and inv["stage"] in ("waiting", "settled") and ask.dump() == inv["data"]["ask"]:       # 没有新东西就别重算，不然用户选好的白选了
            raise ToolError(f"邀约 #{inv['id']} 没有要改的，现在是“{inv['label']}”。对方答应了用 invite_agreed，原来的安排怎么处理用 invite_todo。")
        guess = flat(said.get("city"), 10) if "city" in bad else ""
        friend_place = friend_place or bool(inv and inv["data"].get("friend_place"))       # 补充信息时模型常常不再填这一项
        inv, shown, missing = await self._work(inv, ask, said=turns[-1] if turns else "", guess=guess, friend_place=friend_place)
        if friend_place and ask.who and ("city" in got or SCHOOL.search(got.get("place", ""))):
            self.orbit.memory.spawn(self._remember(ask.who, got, turns), "facts")
        ignored = [WHAT[k] for k in bad if not (k == "city" and "city" in ask.assumed)]
        note = f"\n没采用的参数（用户原话里没有）：{'、'.join(ignored)}。" if ignored else ""
        if missing:
            return (f"邀约 #{inv['id']} 先记下了，还算不了。请用户一次说清：{'；'.join(view.questions(inv, missing))}。只问这些，不要猜也不要问别的；"
                    f"用户答了就再调 invite_check，带上 invite_id={inv['id']}，只填新说的。" + note)
        return view.for_model(inv, shown) + note

    async def paste(self, raw: str, channel: str | None) -> str:
        """/邀约 <朋友的原文>。原文只给隔离分读器；出错也不能把它写进日志，所以在这里接住。"""
        report_progress("正在读这段话")
        try:
            with self.orbit.tracer.span("invite", "read"):
                got = await read_pasted(self.orbit.quarantine_llm, raw)
        except Exception as e:
            log.warning("invite reader failed: %s", type(e).__name__)
            return f"分读的模型没有回应（{type(e).__name__}），这段话没有保存。过会儿再发一次，或者直接用自己的话告诉我谁约你、哪天、去哪。"
        if not got["invite"]:
            return "这段话里没看出有人约你见面，没有保存。要是我看漏了，直接用自己的话说一句就行：谁约你、哪天、去哪。"
        ask = merge(Ask(), got, self.clock.now().date())
        inv, shown, missing = await self._work(None, ask, said=raw, raw=raw[:RAW_CHARS], injection=got["injection"], channel=channel)
        return self._reply(inv, shown, missing)

    async def edit(self, inv: dict, text: str, channel: str | None) -> str:
        """/邀约 3 改 下午 2 点，待 3 小时。用户亲手敲的，整句都拿来认。"""
        named = re.search(r"城市\s*[:：]?\s*([一-龥]{2,8})", text)
        city = named[1] if named else next(iter(cities_in(text)), "")
        ask = Ask.load(inv["data"]["ask"])
        before = ask.dump()
        ask = merge(ask, {"when": text, "city": city}, self.clock.now().date())
        if ask.dump() == before and inv["stage"] != "asking":
            return "没看出要改什么。可以改哪天、几点、待多久、哪个城市，比如 `/邀约 3 改 下周六下午 2 点，待 3 小时`、`/邀约 3 改 城市 杭州`。"
        return self._reply(*await self._work(inv, ask, said="", channel=channel))

    def _reply(self, inv: dict, shown: bool, missing: list[str]) -> str:
        if missing:
            return (f"记下了邀约 #{inv['id']}：{view.headline(inv)}。还差一点才能算：{'；'.join(view.questions(inv, missing))}？"
                    f"直接告诉我，或者发 `/邀约 {inv['id']} 改 …`。")
        return f"对照好了：{view.headline(inv)}。几种选择在卡片上，点一个就行。" if shown else view.make_card(inv)[1]

    # ---------------- 主流程 ----------------
    async def _work(self, inv: dict | None, ask: Ask, *, said: str, guess: str = "", raw: str | None = None, injection=False, friend_place=False,
                    channel: str | None = None) -> tuple[dict, bool, list[str]]:
        """补全 → 缺关键信息就存成“等你补充” → 否则对照、存下来、发卡片。算完才写库，中途打断不留半条。"""
        self.book.tidy()
        home, today = home_city(self.orbit), self.clock.now().date()
        if ask.day and ask.day < today:
            raise ToolError(f"{compare.day_label(ask.day)}已经过去了。请用户再说一下是哪天。")
        find_city(ask, said, home, self._facts_about(ask.who), guess)
        missing = ask.missing() + (["home"] if ask.city and not home and not is_local(ask, home) else [])
        old = inv["data"] if inv else {}
        data = {"pasted": raw is not None or bool(old.get("pasted")), "injection": injection or bool(old.get("injection")),
                "friend_place": friend_place or bool(old.get("friend_place")),
                "plans": old.get("plans") or [], "handled": old.get("todos") or old.get("handled") or [],      # 改时间：排过的行程、交代过的安排还认得
                "asks": old.get("asks", 0), "missed": old.get("missed") or []}
        if inv:
            self.follow.stop(inv["id"])
        if missing:
            id_ = inv["id"] if inv else self.book.add(raw=raw)
            self.book.save(id_, stage="asking", who=ask.who, day=ask.day, data={**data, "ask": ask.dump()}, rec=None, chosen=None,
                           asked=(inv["asked"] if inv else 0) + 1)
            return self.book.get(id_), False, missing
        with self.orbit.tracer.span("invite", "compare"):
            done = await self._compare(ask, home, inv["id"] if inv else None)
        id_ = inv["id"] if inv else self.book.add(raw=raw)
        self.book.save(id_, stage="deciding", who=ask.who, day=ask.day, data={**data, **done, "asks": data["asks"] or 1}, rec=done["rec"], chosen=None,
                       rev=(inv["rev"] if inv else 0) + 1)
        fresh = self.book.get(id_)
        return fresh, await self.orbit.show_card(*view.make_card(fresh), channel=channel), []

    async def _compare(self, said: Ask, home: str, own_id: int | None) -> dict:
        now, local, ask = self.clock.now(), is_local(said, home), Ask.load(said.dump())
        fill_defaults(ask, home)
        plan = way.build(ask.day, ask.start, ask.hours, ask.nights, 0, self.tz)
        report_progress("正在对照日程" if local else f"正在查去{ask.city}的车次")
        got = await way.look_up(self.sources, home, ask.city, plan, now.date(), local=local)
        plan, notes = way.settle(plan, got, now, local=local, assumed_start="start" in ask.assumed)
        ask.assumed.update(notes)
        ask.start, ask.nights = plan.start, plan.nights
        if plan.nights:
            ask.assumed.pop("hours", None)
        cal = await self.calendar([plan.day + timedelta(days=i) for i in range(-1, compare.MOVE_DAYS + plan.nights + 3)])
        facts, calendar = self.facts(plan, now, own_id, cal), cal[1]
        opts, rec = compare.options(plan, facts, local=local, meal=bool(MEAL.search(ask.matter)))
        return {"ask": said.dump(), "eff": ask.dump(), "way": {k: got[k] for k in ("minutes", "text", "kind")}, "options": opts, "rec": rec, "calendar": calendar,
                "why": compare.reason(opts, rec, calendar), "why_model": compare.reason(opts, rec, calendar, "model")}

    async def calendar(self, span: list[date]) -> tuple[dict, str]:
        """→ ({哪天: 那天的日程}, "ok" / "none" 没接日历 / 出错的类型)。读不到不拦着，但要让用户知道没核对。"""
        if not calendar_urls(self.orbit):
            return {}, "none"
        tz = self.tz
        try:
            texts = await calendar_texts(self.orbit)
            return await asyncio.to_thread(lambda: {d: [e for t in texts for e in parse_ics(t, d, tz=tz)] for d in span}), "ok"      # 大日历要解析几秒，别卡住网关
        except Exception as e:
            log.warning("invite calendar check failed: %s", type(e).__name__)
            return {}, type(e).__name__

    def facts(self, plan: compare.Plan, now: datetime, own_id: int | None, cal: tuple[dict, str]) -> compare.Facts:
        """收集要对照的东西。own_id：正在算的这条邀约自己，它的行程、交代过的安排、用户自己记进日历的那一笔都不算撞上。"""
        store, days = self.store, cal[0]
        moving, tracked = [], set()
        for g in goals.live_goals(store):
            t = goals.TEMPLATES.get(g["constraints"].get("template"))
            s = t.summary(store, self.clock, g) if t and g["status"] == "active" else {}
            if s.get("total") and (s.get("days_left") or 0) > 0 and not s.get("passed"):
                moving.append({"id": g["id"], "title": g["goal"], "left": s["total"] - s["done"], "days_left": s["days_left"], "behind": bool(s.get("behind"))})
                tracked |= {g["id"], g["constraints"].get("path_id")}
        due = [{"id": t["id"], "text": t["goal"], "due": t["deadline"], "mail": False} for t in list_tasks(store)
               if t["deadline"] and t["kind"] != "trip" and t["id"] not in tracked]
        due += [{"id": r["id"], "text": r["text"], "due": r["due_at"], "mail": True} for r in store.list_reminders("open")]
        jobs = [{"id": j.id, "text": j.prompt, "kind": j.kind, "days": j.days or [], "at": j.next_run,
                 "minute": sum(int(x) * k for x, k in zip((j.at or "0:0").split(":"), (60, 1))) if j.kind == "weekly" else 0}
                for j in self.orbit.reminders.scheduler.jobs.values()
                if not j.builtin and j.enabled and j.handler == "reminder" and j.kind in ("once", "weekly")]
        own = self.book.get(own_id) if own_id else None
        own_trip = of_plan(store, own["data"].get("plans") or []) if own else None
        others = [{"id": x["id"], "who": x["who"], "day": x["day"], "stage": x["label"]} for x in self.book.list("deciding", "waiting", "settled")
                  if x["id"] != own_id and not of_plan(store, x["data"].get("plans") or [])]             # 已经存成行程的，行程那边会报
        dealt = {t["key"] for k in ("handled", "todos") for t in own["data"].get(k) or [] if not todo.is_open(t)} if own else set()    # 已经交代过的不再算撞上

        def events(d):
            return [e for e in days.get(d, []) if own is None or not (todo.key_of("event", e["start_ts"], e["title"]) in dealt
                                                                      or compare.same_thing(e["title"], own["who"], view.ask_of(own).city))]
        return compare.Facts(events, now, lambda a, b: overlapping_trips(store, a, b, exclude=own_trip and own_trip["id"]),
                             tuple(others), tuple(moving), tuple(due), tuple(jobs))

    # ---------------- 朋友的信息 ----------------
    def _facts_about(self, who: str) -> list[dict]:
        """长期记忆里提到这个人的事实，新的在前。按名字找，不调向量模型。"""
        return [f for f in self.store.select(("fact",), order="created_at") if who in f["text"]] if len(who) >= 2 else []

    async def _remember(self, who: str, got: dict, turns: list[str]):
        """用户自己说的“谁在哪个学校、哪个城市”是长期有用的，记成一条事实，附原话。这次几号去、去干什么不记。"""
        school, city = got.get("place", "") if SCHOOL.search(got.get("place", "")) else "", got.get("city", "")
        text = f"{who}的学校是{school}" + (f"，在{city}" if city else "") if school else f"{who}在{city}"
        if any(all(x in f["text"] for x in (school, city) if x) for f in self._facts_about(who)):
            return
        quote = next((s.strip() for t in reversed(turns) for s in re.split(r"[。！？!?\n；;，,]", t) if (school or city) in s), "")
        vec = (await self.orbit.memory.embedder.embed([text]))[0]
        n = len(self.orbit.session.events)
        source = {"origin": "owner", "session": self.orbit.session_name(), "events": [max(0, n - 1), n], "qv": 1, "side": "auto"}
        if len(squeeze(quote)) >= 4 and not self.store.check_write(quote):
            source["quote"] = quote[:120]
        self.store.add("fact", text, importance=5, vec=vec, source=source, space="life", reason="用户说起邀约时提到的")

    # ---------------- 选择、取消、查看 ----------------
    def choose(self, inv: dict, key: str) -> tuple[str, dict | None]:
        """→ (结果, 选成了的话是更新后的邀约，接着发回复草稿)"""
        picked = next((o for o in inv["data"].get("options", []) if o["key"] == key), None)
        if inv["stage"] != "deciding" or picked is None:
            return f"邀约 #{inv['id']} 现在是“{inv['label']}”，不能再选。发 `/邀约 {inv['id']}` 看现在的情况。", None
        data = {**inv["data"], "picked": picked}
        if key == "decline":
            self.book.save(inv["id"], stage="declined", chosen=key, data=data)
            return f"记下了：这次婉拒{inv['who']}。原来的安排都不用动。回复拟好了，我不会替你回复。", self.book.get(inv["id"])
        day = date.fromisoformat(picked["day"])
        self.book.save(inv["id"], stage="waiting", chosen=key, day=day, data=data)
        n = len(todo.build(picked))
        return (f"记下了：{picked['label']}，{compare.day_label(day)} {compare.hm(picked['start'])} 见。回复拟好了，我不会替你回复。"
                + (f"撞上的 {n} 件安排，等对方答应了再一件件处理。" if n else "")), self.book.get(inv["id"])

    def _clicked(self, value: dict) -> dict | None:
        """卡片对应的那条邀约；后来又重算过的，旧卡片不算数。"""
        inv = self.book.get(int(value.get("invite_id") or 0))
        if inv is not None and inv["rev"] != value.get("rev"):
            raise ToolError(f"这张卡片过期了，后来又重算过。发 `/邀约 {inv['id']}` 看最新的。")
        return inv

    def _button(self, value: dict, act) -> dict | None:
        """三种卡片共用：act(邀约) → (结果, 接着要发的卡片 [(卡片, 文字版), 不带标题的一句] 或 None)。接着发的卡片在后台发，先把结果说了。"""
        try:
            inv = self._clicked(value)
            if inv is None:
                return None
            text, then = act(inv)
        except ToolError as e:
            return {"text": str(e)}
        if then:
            self.orbit.spawn(self.follow.present(*then, value.get("channel")), name="invite_card")
        return {"text": text, "id": inv["id"]}

    def on_card(self, value: dict) -> dict | None:
        def act(inv):
            text, fresh = self.choose(inv, str(value.get("action")))
            return text, fresh and (self.follow.reply_card(fresh), self.follow.safe_reply(fresh))
        return self._button(value, act)

    def on_reply(self, value: dict) -> dict | None:
        def act(inv):
            if value.get("action") == "drop":
                return self.cancel(inv["id"]), None
            if value.get("action") == "why":
                return "原因写进去了。", (self.follow.reply_card(inv, why=True), self.follow.safe_reply(inv))
            return self._agree(inv, value.get("channel")), None
        return self._button(value, act)

    def on_todo(self, value: dict) -> dict | None:
        def act(inv):
            n = int(value.get("n") or 0)
            text, fresh = self.follow.act(inv, n, str(value.get("action")))
            return text, fresh and (self.follow.todo_card(fresh, n), f"{text}发 `/邀约 {inv['id']} 通知 {n}` 或 `/邀约 {inv['id']} 退票 {n}` 看。")
        return self._button(value, act)

    def _agree(self, inv: dict, channel: str | None) -> str:
        """用户点了按钮或敲了命令。行程和逐件的卡片在后台接着发。"""
        inv = self.follow.agree(inv)
        self.follow.start(inv, channel)
        return self.follow.settled_text(inv)

    # ---------------- 选完以后，用户在对话里说的 ----------------
    def guard_agreed(self, invite_id: int = 0, quote: str = "", **_):
        """“对方答应了”只能是用户说的：别让模型从自己拟的回复里得出来。"""
        if check_verbatim({"quote": [quote]}, [t["text"] for t in self.orbit.session.user_turns()][-RECENT_TURNS:]):
            raise ToolError("quote 要逐字照抄用户说对方答应了的那句话。用户没说过就先问，不要自己认定。")

    async def agreed(self, invite_id: int, quote: str = "") -> str:
        inv = self.follow.agree(self._get(invite_id))
        n = await self.follow.ask_todos(inv, None)
        out = [f"邀约 #{inv['id']} 定下来了：{view.headline(inv)}，{compare.hm(inv['data']['picked']['start'])} 见。"]
        if n:
            out.append(f"撞上的 {n} 件原有安排，每件一张卡片跟在你这条回复后面，用户在上面选怎么处理。")
        if self.follow.away(inv):
            out.append(await self.follow.plan(inv, None, live=True))
        return "\n".join([*out, "回复用一两句话说清就行，不要重复卡片内容，也不要说已经通知了谁、退了票。"])

    async def reply_draft(self, invite_id: int, why: bool = False) -> str:
        inv = self._get(invite_id)
        if not inv["data"].get("picked"):
            raise ToolError(f"邀约 #{inv['id']} 用户还没选去不去，先在卡片上选。")
        if why and reply.blocker(inv):
            await self.follow.present(self.follow.reply_card(inv, why=True), self.follow.safe_reply(inv), None)
            return "写明原因的那份在卡片上，会跟在你这条回复后面。原因你看不到，不要猜。"
        return f"拟好的回复：{reply.draft(inv)}\n可以按用户要的口气改写，日子和钟点不能变。给用户自己复制去发，不要说已经发了。"

    async def todo_act(self, invite_id: int, item: int, action: str, depart: str = "") -> str:
        inv = self._get(invite_id)
        if action not in TODO_VERBS.values():
            raise ToolError(f"action 只能是 {'、'.join(TODO_VERBS.values())}。")
        text, fresh = self.follow.act(inv, item, action, self._depart(inv, item, depart) if depart else None)
        if fresh is None:
            return text
        await self.follow.present(self.follow.todo_card(fresh, item), text, None)
        return f"{text}在卡片上，会跟在你这条回复后面。这件事你只看得到时间，别猜是什么；不要说已经通知了或者退了票。"

    def _depart(self, inv: dict, n: int, said: str) -> float:
        """票面几点开：只认用户原话里的，日期没说就是那件事的那天。"""
        got, _ = verbatim({"when": said}, [t["text"] for t in self.orbit.session.user_turns()][-RECENT_TURNS:])
        items = inv["data"].get("todos") or []
        at = todo.departure(items[n - 1], self.tz) if 1 <= n <= len(items) else None
        minute, exact = parse_clock(got.get("when", ""))
        day = parse_day(got.get("when", ""), self.clock.now().date())[0] or (at and at.date())
        if minute is None or not exact or day is None:
            raise ToolError("没认出是几点开车。depart 要照抄用户的原话，比如“8:30”“1 月 1 日 8 点半”；用户没说清就问一句。")
        return datetime(day.year, day.month, day.day, minute // 60 % 24, minute % 60, tzinfo=self.tz).timestamp()

    def missed(self, inv: dict, what: str) -> tuple[str, dict | None]:
        """/邀约 3 漏了 周五下午的组会：记一笔，已经定了的当场加进要处理的。→ (结果, 要接着发卡片的话是更新后的邀约)"""
        if not what or not inv["data"].get("picked"):
            return f"漏了哪件撞上的事？选完以后发 `/邀约 {inv['id']} 漏了 周五下午的组会` 这样说。", None
        if self.store.check_write(what):
            return "这句里有不该存的内容（密钥、证件号这类），没有记。", None
        d, item = inv["data"], todo.said(what[:40])
        settled = inv["stage"] == "settled"
        self.book.patch(inv["id"], missed=[*(d.get("missed") or []), item["text"]], **({"todos": [*(d.get("todos") or []), item]} if settled else {}))
        said = "记下了，是我漏的。日历、任务和目标里没有的事我看不到，记进日历下次就能对照。"
        return said + ("" if settled else f"要换时间就发 `/邀约 {inv['id']} 改 …`。" if inv["stage"] == "waiting" else ""), self.book.get(inv["id"]) if settled else None

    # ---------------- 任务页 ----------------
    def page(self, name: str) -> dict | None:
        """任务页的“邀约”一栏：等你决定 → 等朋友回话 → 已定 → 最近一周办完的。"""
        if name != "tasks":
            return None
        self.book.tidy()
        rows = sorted(self.book.list(), key=lambda x: OPEN.index(x["stage"])) + self.book.recent(7)[::-1]
        return {"invites": [view.row(x, self.follow.trip_state(x) if x["stage"] == "settled" else "") for x in rows]}

    def page_request(self, msg: dict) -> dict:
        """页面上的按钮和敲命令一样，走同一个函数。去不去、怎么处理还是在对话的卡片上选。"""
        inv = self._get(int(msg.get("id") or 0))
        if msg.get("action") == "done":
            text, _ = self.follow.act(inv, int(msg.get("n") or 0), todo.DONE)
        elif msg.get("action") == "cancel":
            text = self.cancel(inv["id"])
        else:
            raise ValueError("只能标记办完或取消")
        return {"type": "tasks_result", "text": text, **self.orbit.page("tasks")}

    def startup(self):
        self.book.tidy()
        self.follow.recover()

    def cancel(self, invite_id: int) -> str:
        inv = self._get(invite_id)
        if inv["stage"] not in OPEN:
            return f"邀约 #{inv['id']} 已经是“{inv['label']}”了。"
        left = self.follow.left_behind(inv)
        self.book.save(inv["id"], stage="cancelled")
        return f"已取消邀约 #{inv['id']}（{view.headline(inv)}）。" + ("要是已经答应过对方，记得说一声。" if inv["stage"] in ("waiting", "settled") else "") + left

    def listing(self) -> str:
        self.book.tidy()
        rows = self.book.list()
        return "还没办完的邀约：\n" + view.listing(rows) if rows else "现在没有要处理的邀约。有人约你时说一句就行，比如“小林问我下周五去不去他学校玩”。"

    async def command(self, arg: str, channel: str | None = None) -> str:
        try:
            return await self._command(arg, channel)
        except ToolError as e:
            return str(e)

    async def _command(self, arg: str, channel: str | None) -> str:
        if arg.strip() == "成绩":
            return view.score([x for x in self.book.list(*STAGES) if x["chosen"]])
        m = _ONE.fullmatch(arg.strip())
        inv = self.book.get(int(m[1])) if m else None
        if m and inv is None and (m[2] or m[0] == arg.strip().lstrip("#")):
            return f"没有编号 {m[1]} 的邀约。发 /邀约 看有哪些。"
        if inv is None:
            return await self.paste(arg.strip(), channel)
        verb, rest = m[2], (m[3] or "").strip()
        if verb == "删除":
            left = self.follow.left_behind(inv)
            self.book.delete(inv["id"])
            return f"已删除邀约 #{inv['id']}，连同朋友的原文，找不回来了。" + left
        if verb == "改":
            return await self.edit(inv, rest, channel)
        opts = [o["key"] for o in inv["data"].get("options", [])]
        if verb == "选" and not (rest.isdigit() and 1 <= int(rest) <= len(opts)):
            return f"选第几种？1 到 {len(opts)}。"
        if verb in ("选", "去", "婉拒"):
            text, fresh = self.choose(inv, opts[int(rest) - 1] if verb == "选" else {"去": "go", "婉拒": "decline"}[verb])
            return await self._with_card(text, self.follow.reply_card(fresh), channel) if fresh else text
        if verb == "答应了":
            return self._agree(inv, channel)
        if verb == "行程":
            return await self.follow.resend_trip(inv, channel)
        if verb == "停":
            return "停下了，行程没排完。" + f"要接着排就发 `/邀约 {inv['id']} 行程`。" if self.follow.stop(inv["id"]) else "现在没有在排行程。"
        if verb == "漏了":
            text, fresh = self.missed(inv, rest)
            return await self._with_card(text, self.follow.todo_card(fresh, len(fresh["data"]["todos"])), channel) if fresh else text
        if verb in TODO_VERBS:
            n = int(rest) if rest.isdigit() else 1 if len(inv["data"].get("todos") or []) == 1 else 0
            text, fresh = self.follow.act(inv, n, TODO_VERBS[verb])
            return await self._with_card(text, self.follow.todo_card(fresh, n), channel) if fresh else text
        if verb == "回复" or inv["stage"] == "waiting":
            if not inv["data"].get("picked"):
                return "还没选去不去，选了才有回复。"
            return await self._with_card(f"{view.headline(inv)}：{inv['label']}。", self.follow.reply_card(inv, why="原因" in rest), channel)
        if inv["stage"] == "deciding":
            return self._reply(inv, await self.orbit.show_card(*view.make_card(inv), channel=channel), [])
        if inv["stage"] == "settled":
            text = self.follow.detail(inv)
            for n, x in enumerate(inv["data"].get("todos") or [], 1):
                if x["acts"] is None:                       # 晚间提到的新冲突还没有卡片，看详情时补上
                    text = await self._with_card(text, self.follow.todo_card(inv, n), channel)
            return text
        picked = inv["data"].get("picked")
        return f"{view.headline(inv)}：{inv['label']}。" + (f"你选的是“{picked['label']}”。" if picked else "")

    async def _with_card(self, text: str, made: tuple[dict, str], channel: str | None) -> str:
        """命令的回复带一张卡片；渠道发不了卡片就把文字版接在后面。斜杠命令的回复不进会话，可以带日历标题。"""
        return text if await self.orbit.show_card(*made, channel=channel) else f"{text}\n\n{made[1]}"

    def turn_start(self, turn) -> str | None:
        """贴原文、点卡片都不在对话里，接着说“改成下午到”时模型不知道在说哪件事：把编号和进度带上。里面没有外部文字。"""
        now = self.clock.time()
        rows = [x for x in self.book.list() if now - x["updated_at"] < FOLLOW_UP.get(x["stage"], FOLLOW_UP_DAY)] if turn.from_user else []
        if not rows:
            return None
        x = max(rows, key=lambda r: r["updated_at"])
        more = ""
        if x["stage"] == "waiting":
            more = "说对方答应了就调 invite_agreed；"
        elif x["stage"] == "settled":
            items = [f"{n}. {t['model']}（{todo.state(t)}）" for n, t in enumerate(x["data"].get("todos") or [], 1)]
            more = f"撞上的原有安排：{'；'.join(items)}，说怎么处理或办完了就调 invite_todo；" if items else ""
            more += f"说漏了哪件撞上的事，让用户发 `/邀约 {x['id']} 漏了 <什么事>`；"
        return (f'<open_invite id="{x["id"]}" stage="{x["label"]}">用户这句话要是在补充或改动这个邀约，就调 invite_check 带上这个 invite_id；'
                f"{more}不相干就当没看到，不要主动提。</open_invite>")
