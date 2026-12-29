"""重启之后把没办完的接上（D97）。

程序随时可能被强行结束：断电、系统更新、出错、在任务管理器里被杀。再起来时分两步：
- prepare：渠道开张之前，拿会话日志和数据库对账。日志为准，只补日志、改状态，不发消息；
- run：有地方回话了再动手。从电脑来的等窗口连上来，从手机来的等手机连上；等了一分钟还没有，就换另一边。

没处理的话：刚过去不久的直接接着处理，隔久了的先问一句。做到一半的那一轮见 unfinished.py。
等用户点头的写操作也归这里：点了之后开一轮，由代码先把那一步做掉，再让模型接着往下说。
"""
import asyncio
import json
import logging
from functools import partial

from . import cards
from .approval import PREFIX, WAITING, call_of, head, late_card
from .channels import Inbound
from .clock import fmt_time
from .unfinished import FRESH, MAX_TRIES, RUNNING, UNFINISHED

log = logging.getLogger("myagent.gateway")
SOURCE = "restart"           # 这类通知的来源名，中文叫法在 names.py


class Recovery:
    def __init__(self, gw):
        self.gw, self.mail, self.approvals, self.steps, self.unfinished = gw, gw.mail, gw.approvals, gw.steps, gw.unfinished
        self.clock, self.store = gw.clock, gw.memory.store
        self.todo: list[tuple] = []          # [(从哪个渠道来的, async 做什么(往哪个渠道回))]
        self.cards: list[dict] = []          # 上次排着队、没来得及发的卡片
        self.wake = asyncio.Event()          # 有窗口或手机连上来了
        self.wait = 60.0
        self.going = False           # run 正在跑
        self.approvals.on_parked = self.parked

    # ---------------- 对账 ----------------
    def start(self):
        """对账自己出了错也不能让网关起不来：没做完的那件不接了，告诉用户。没处理的话和审批还在，下次再对。"""
        try:
            self.prepare()
        except Exception:
            log.exception("重启后对账出错")
            self.store.kv_set(RUNNING, None)
            self.store.kv_set(UNFINISHED, None)
            self.todo.clear()
            self._tell("local", "网关刚才停过，上次没办完的事没能接上（详情在网关日志里）。要接着做的话，再跟我说一遍。")

    def prepare(self):
        gw, session = self.gw, self.gw.main_agent().session
        self.mail.purge()
        asking = False
        for r in self.approvals.rows("asking", "open"):          # 停在“等你点头”：这一步肯定没做，继续等
            if r["session"] == session.path.name and any(c["id"] == r["call_id"] for c in session.open_calls):
                self.approvals.park(r["id"])
                session.close_calls(WAITING.format(n=r["id"]))
                asking = True
            elif r["state"] == "asking":
                self.approvals.finish(r["id"], "expired")
        self.steps.fill(gw.main_agent())
        channel = (self.store.kv_get(RUNNING) or {}).get("channel")
        if said := self.unfinished.found(session, asking=asking):
            self._tell(channel, said, note=asking)      # 补发的回复本来就在日志里
        left = self.unfinished.left()
        for r in self.approvals.rows("doing", "approved"):       # 用户事后批准的那一步
            if left and left["approved"] == r["id"]:             # 跟着没做完的那一轮走
                call, row = self.steps.cut(session) or (None, None)
                if call and call["id"] == f"{PREFIX}{r['id']}" and row is None:
                    self.approvals.reopen(r["id"])               # 一点没做：再执行时还认得出是批准过的
                elif r["state"] == "doing":
                    self.approvals.finish(r["id"], "done")
            elif r["state"] == "doing":
                self.approvals.finish(r["id"], "done")
            else:
                self.todo.append((r["channel"], partial(self._approved, r["id"])))
        self.cards = [dict(r) for r in self.store.db.execute("SELECT * FROM card_queue ORDER BY id")]
        if left and not left["asked"]:
            self.todo.insert(0, (left["channel"], self._go_on))
        else:
            self.todo += [(c["channel"], partial(self._card, c)) for c in self.take_cards()]
        if not left:
            session.close_calls()
            self.steps.clear()
        for r in self.mail.rows("doing"):
            self.mail.done(r["id"])
            self._tell(r["channel"], f"重启前正在执行这条命令，不确定做完没有，我没有重做：{r['text'][:200]}")
        logged = {e["inbox"] for e in session.events if "inbox" in e}
        for r in self.mail.rows("waiting"):
            if r["id"] in logged:            # 写进日志之后、来得及记下来之前停的
                self.mail.done(r["id"])
            else:
                self.todo.append((r["channel"], partial(self._again_or_ask, r)))
        for r in self.approvals.waiting():
            if r["channel"].startswith("local"):
                self.todo.append((r["channel"], partial(self._card_to_phone, r["id"])))

    def crashed(self, info: dict | None):
        """上次连着崩溃、守护进程停手了（pa/supervise.py）：现在起来了，告诉用户为什么停过一阵子。"""
        if info:
            self._tell("local", f"网关之前连着崩溃了 {info['count']} 次，{fmt_time(info['at'])} 停了，现在才重新起来，这中间的提醒可能错过了。"
                                f"最后一次的原因：{self.store.redact_sensitive(info['why'])}")

    async def _go_on(self, place: str):
        """没做完的那一轮：放心的自己接着做，别的先问。"""
        if (left := self.unfinished.left()) is None:
            return
        if self.unfinished.safe(left):
            what, did = self.unfinished.about(left)
            try:
                await self._say(place, f"网关刚才停了一下，现在又起来了。{what}还没做完，我接着做。{did}")
            finally:                         # 这句没发出去也接着做
                self.unfinished.go(place)
            return
        for c in self.take_cards():
            await self._card(c, place)
        card, text = self.unfinished.ask()
        await self.gw.channels[place].send_card(card, text_fallback=text)

    def take_cards(self) -> list[dict]:
        out, self.cards = self.cards, []
        return out

    async def _card(self, row: dict, place: str):
        """断掉之前排着队、没发出去的卡片。"""
        await self.gw.channels[place].send_card(json.loads(row["card"]), text_fallback=row["fallback"])
        self.gw.card_sent(row["id"])

    # ---------------- 接上 ----------------
    def bring(self, card: dict, text: str, origin: str):
        """后台的活做完了，把卡片送到派活的那边；电脑上的发到现在开着的窗口，没有窗口就等一会儿再发手机，都没有就等到有为止。存着，程序停了也不丢。"""
        with self.store.db as db:
            n = db.execute("INSERT INTO card_queue(channel, card, fallback, at) VALUES (?, ?, ?, ?)",
                           (origin, json.dumps(card, ensure_ascii=False), text, self.clock.time())).lastrowid
        self.todo.append((origin, partial(self._card, {"id": n, "card": json.dumps(card, ensure_ascii=False), "fallback": text})))
        self.wake.set()
        if not self.going:
            self.gw.spawn(self.run(), name="bring", fresh=True)

    async def run(self):
        if self.going:
            return self.wake.set()
        self.going = True
        try:
            await self._run()
        finally:
            self.going = False

    async def _run(self):
        loop = asyncio.get_running_loop()
        start = loop.time()
        while self.todo:
            left = self.wait - (loop.time() - start)
            for entry in list(self.todo):
                origin, act = entry
                if place := self.place(origin, patient=left > 0):
                    self.todo.remove(entry)
                    try:
                        await act(place)
                    except Exception:
                        log.exception("重启后接着办的一件事出错了")
            if self.todo:
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), left if left > 0 else None)
                except TimeoutError:
                    pass

    def place(self, origin: str, *, patient: bool = False) -> str | None:
        """从这里来的事，现在往哪个渠道回。窗口的编号每次连上都不一样，所以电脑上的只认“现在开着的那个窗口”。
        patient：先等原来那边，别急着换。没有地方回就是 None。"""
        gw, here = self.gw, origin.startswith("local")
        window = getattr(gw.channels.get("local"), "window", lambda: None)()
        if not here and origin in gw.channels:
            return origin
        if here and window:
            return window
        return None if patient else getattr(gw.remote_channel(), "name", None) if here else window

    async def on_ready(self, conn):
        """一个窗口连上来、画好了：先把等着批准的摆出来，再办没办完的。"""
        for r in self.approvals.waiting():
            await conn.send_card(*late_card(r))
        if (left := self.unfinished.left()) and left["asked"]:
            await conn.send_card(*self.unfinished.ask())
        self.wake.set()

    async def _say(self, place: str, text: str):
        ch = self.gw.channels[place]
        await (ch.send(text, SOURCE) if getattr(ch, "labels_source", False) else ch.send(text))

    def _tell(self, origin: str, text: str, *, note: bool = True):
        async def act(place):
            try:
                await self._say(place, text)
            finally:                         # 没发出去也记进对话：打开就看得到，模型也知道停在哪
                if note:
                    self.gw.note("提醒 · " + SOURCE, text)
        self.todo.append((origin, act))

    async def _again_or_ask(self, row: dict, place: str):
        if self.clock.time() - row["received_at"] <= FRESH and row["tries"] < MAX_TRIES:
            await self.again(row, place)
            return
        self.mail.asked(row["id"])
        why = "处理了几次，每次网关都停了" if row["tries"] >= MAX_TRIES else "当时网关停了，没有处理"
        body = f"{fmt_time(row['received_at'])} 你发来这句，{why}：\n\n{row['text']}"
        value = {"kind": "mail", "id": row["id"]}
        await self.gw.channels[place].send_card(
            cards.card("这句还要处理吗", body, cards.button("处理", "primary", **value, action="yes"), cards.button("不用了", **value, action="no")),
            text_fallback=body + "\n\n还要的话，再发一遍。")

    async def again(self, row: dict, place: str):
        """重新处理这句话。"""
        self.mail.retry(row["id"])
        self.gw.inbox.put_nowait(Inbound(place, row["text"], if_busy="queue", id=row["id"], again=True))

    async def remind(self, item: Inbound):
        """轮到重启前的那句了：先说一声是哪句，不然回复来得没头没尾。"""
        ch = self.gw.channels.get(item.channel)
        try:
            await (ch.recovered(item.text) if hasattr(ch, "recovered") else ch.reply(f"接着处理重启前你发的这句：{item.text[:200]}"))
        except Exception as e:
            log.warning("接着处理前的提示没发出去：%r", e)

    # ---------------- 过后才批准的那一步 ----------------
    async def parked(self, row: dict, channel, shown: bool):
        """等了一会儿没人点，这一轮先往下走。手机上那张卡片还在、过后也能点；窗口里的跟在回复后面再发一张。"""
        if shown and getattr(channel, "keeps_cards", False):
            return
        if getattr(channel, "closed", False):        # 窗口关了：发到别的窗口或手机；都没有，就等下次打开窗口（on_ready）
            channel = self.gw.channels.get(self.place(row["channel"]))
        if hasattr(channel, "send_card"):
            await self.gw._emit_card(channel, *late_card(row), keep=False)       # 重启后由 on_ready 摆出来

    async def _card_to_phone(self, n: int, place: str):
        row = self.approvals.get(n)
        if row["state"] == "open" and not place.startswith("local"):       # 有窗口的话，on_ready 已经摆出来了
            await self.gw.channels[place].send_card(*late_card(row))

    def answer(self, n: int, yes: bool, channel: str | None) -> dict:
        """用户点了过后的那张卡片，或者用了 /审批。"""
        did, text = self.approvals.answer(n, yes)
        if did == "approved":
            self.gw.inbox.put_nowait(self._item(n, self.answer_to(channel)))
        elif did == "denied":
            self.gw.note("审批", text, aside=True)        # 让模型知道不用等了
        return {"text": text}

    def answer_to(self, channel: str | None) -> str | None:
        """接下来的回复发到哪：点按钮的那个渠道。orbit cmd 收到回话就断开了，要换个地方。"""
        ch = self.gw.channels.get(channel)
        return self.place(channel or "local") or channel if ch is None or getattr(ch, "cards_before_reply", False) else channel

    async def _approved(self, n: int, place: str):
        self.gw.inbox.put_nowait(self._item(n, place))

    def _item(self, n: int, channel: str) -> Inbound:
        return Inbound(channel, f"（执行你批准的：{head(self.approvals.get(n))[:40]}）", if_busy="queue", approved=n)

    def step(self, n: int) -> tuple[str, list[dict]]:
        """(这一轮给模型看的话, 先执行的那一步)。"""
        row, session = self.approvals.get(n), self.gw.main_agent().session
        text = f"<approved>用户批准了之前等着的那一步（编号 {n}），程序现在替你执行，结果就在下面。</approved>\n"
        if row["session"] != session.path.name and (said := self.gw.talks.last_said(row["session"], before=row["created_at"])):
            text += f"这是上一段对话里的事，当时用户说的是：「{said[:300]}」\n"
        return text + "做成了：原来的事还有没做完的就接着做，没有就用一两句话告诉用户结果。没做成：说明原因，不要自己换别的办法。", [call_of(row)]
