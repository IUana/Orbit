"""主动发给用户的话（不变量 5）：发不发、发几条由代码决定。

- fixed：早报和晚间打卡，固定两条；proactive：系统发起的其他消息，受安静时段和每日上限约束，第 3 条配额只留给截止日、出发和目标告警；
- user：用户自己要的（提醒、定时任务、跑完的结果），不占配额也不看安静时段（D56），发不出去会重试。
发出去的都补进主会话、同步一份给在线的本机客户端。
手机那边发不出去时（D86），电脑上开着的窗口先弹出来；欠手机的由 jobs.py 每 5 分钟看一次，连得上了就补发，补不上的等下一份早报。
"""
import logging

from .clock import fmt_time, in_window
from .scheduler import Job

log = logging.getLogger("myagent.gateway")
RETRY_DELAYS = (60, 180, 360)   # 用户的提醒失败后 10 分钟内再试 3 次
SHOWN = "电脑上已弹出，手机没收到"   # 写在投递记录的失败原因开头：/remind 里看得到，补发时也按它认


class Delivery:
    def __init__(self, gw):
        self.gw, self.cfg, self.clock, self.store = gw, gw.cfg, gw.clock, gw.memory.store
        self._popped: set[tuple] = set()      # 今天已经在电脑上先弹过、手机还没收到的：重试时不再弹一遍

    async def _pop_here(self, text: str, source: str, *, once: str = "") -> bool:
        """手机没发出去：电脑上开着 Orbit 就先在这里弹出来。12-27 断网 13 个小时，提醒只往手机发，开着的窗口一声没吭。
        once：同一件事会反复重试的（早晚报、急事），一天只弹一次；弹过了也返回 False，让调用方接着等手机那边。"""
        local, meant = self.gw.channels.get("local"), self.gw.push_channel()
        key = (f"{self.clock.now():%Y-%m-%d}", once)
        if local is None or local is meant or (once and key in self._popped):
            return False
        try:
            await local.send(text, source, missed=getattr(meant, "name", ""))
        except Exception as e:                 # 没有开着的窗口：等手机那边重试
            log.info("电脑上也没弹出来（%s）：%s", source, e)
            return False
        if once:
            self._popped = {k for k in self._popped if k[0] == key[0]} | {key}
        log.info("手机没发出去，先在电脑上弹出了（%s）", source)
        return True

    async def fixed(self, kind: str, text: str, items, *, card: dict | None = None, date_str: str | None = None) -> bool:
        """发送固定两条（早报 / 晚间打卡）：先落库 briefs 占位防重发，不受 08:00 静默窗口拦截。

        发送失败时要撤掉占位：否则这一天这条固定消息被当成「已发」，补发和重试都不会再来。
        """
        now = self.clock.now()
        today = date_str or now.strftime("%Y-%m-%d")
        if self.store.get_brief(today, kind) is not None:
            return False
        self.store.save_brief(today, kind, items, text, sent_at=now.timestamp())
        channel = self.gw.push_channel()
        try:
            if card is not None and hasattr(channel, "send_card"):
                await channel.send_card(card, text_fallback=text)
            else:
                await channel.send(text)
        except Exception:
            self.store.delete_brief(today, kind)
            log.exception("固定消息发送失败（%s %s，渠道 %s）：已撤掉 briefs 占位，连得上了会补发",
                          today, kind, getattr(channel, "name", "?"))
            if await self._pop_here(text, kind, once=kind):       # 断网时写的这份多半不全，补发到手机的会重新写
                self.gw.note(f"主动消息 · {kind}（手机没收到，先在电脑上显示）", text)
            return False
        key = f"proactive:{today}"
        self.store.kv_set(key, self.store.kv_get(key, 0) + 1)
        await self._mirror(text, kind, channel)
        self.gw.note(f"主动消息 · {kind}", text)
        log.info("固定消息已发送（%s %s）：%s", today, kind, text[:120].replace("\n", " "))
        return True

    async def user(self, text: str, source: str, *, not_memory: bool = False) -> tuple[bool, str]:
        """用户要求的提醒、跑完的结果：不看安静时段、不占主动消息配额（不变量 5）。返回 (用户看得到了没有, 失败原因)。
        这里不重试，所以手机发不出去、电脑上弹出来了，也算给到了。"""
        ok, err = await self._to_phone(text, source, not_memory=not_memory)
        if not ok and await self._pop_here(text, source):
            self.gw.note(f"提醒 · {source}", text, not_memory=not_memory)
            return True, ""
        return ok, err

    async def _to_phone(self, text: str, source: str, *, not_memory: bool = False, seen: bool = False) -> tuple[bool, str]:
        """发到该发的渠道（绑定了手机就是手机）。seen：电脑上已经弹过、也记进对话了，只差手机这一份。"""
        channel = self.gw.push_channel()
        try:
            await (channel.send(text, source) if getattr(channel, "labels_source", False) else channel.send(text))
        except Exception as e:
            log.exception("用户提醒发送失败（%s，渠道 %s）", source, getattr(channel, "name", "?"))
            return False, f"{type(e).__name__}: {e}"[:200]
        if not seen:
            await self._mirror(text, source, channel)
            self.gw.note(f"提醒 · {source}", text, not_memory=not_memory)
        log.info("用户提醒已发送（%s，渠道 %s，不占配额）：%s", source, getattr(channel, "name", "?"),
                 text[:120].replace("\n", " "))
        return True, ""

    async def user_job(self, job: Job, text: str, *, rid: int | None = None) -> bool:
        if rid is None:
            rid = self.gw.reminders.begin(job, self.clock.time())
        ok, err = await self._to_phone(text, job.name)
        if ok:
            self.gw.reminders.finish(rid, job, "sent", attempts=1, text=text[:500])
            return True
        seen = await self._pop_here(text, job.name)
        if seen:
            self.gw.note(f"提醒 · {job.name}（手机没收到，先在电脑上弹出）", text)
        self.gw.spawn(self._retry(job, text, rid, err, seen), name=f"retry:{job.id}")
        return False

    async def _retry(self, job: Job, text: str, rid: int | None, err: str, seen: bool = False):
        attempts = 1
        for delay in RETRY_DELAYS:
            await self.clock.sleep(delay)
            attempts += 1
            ok, err = await self._to_phone(text, job.name, seen=seen)
            if ok:
                self.gw.reminders.finish(rid, job, "sent", attempts=attempts, text=text[:500])
                return
        self.gw.reminders.finish(rid, job, "failed", attempts=attempts, error=f"{SHOWN}：{err}" if seen else err, text=text[:500])
        if not seen:         # 用户下一次说话时模型能看到；连上之后再单独补报一次
            self.gw.note(f"错过的提醒 · {job.name}", f"重试 {attempts} 次仍没发出去（{err}）。原文：{text}")
        log.error("用户提醒 %s（%s）重试 %d 次仍失败：%s", job.name, job.id, attempts, err)

    async def report_missed(self) -> int:
        rows = self.store.reminder_unreported_failures()
        if not rows:
            return 0
        lines = [f"- {r['name']}（原定 {fmt_time(r['due_at']) if r['due_at'] else '—'}）：{(r['text'] or '')[:200]}"
                 for r in rows]
        seen = all((r["error"] or "").startswith(SHOWN) for r in rows)      # 电脑上都弹过了，就只补手机那一份
        ok, _ = await self._to_phone("📭 这些提醒之前没发出去：\n" + "\n".join(lines), "missed-reminders", seen=seen)
        if ok:
            self.store.reminder_mark_reported([r["id"] for r in rows])
        return len(rows) if ok else 0

    def blocked(self, now, *, urgent_deadline: bool = False) -> str:
        """系统发起的主动消息为什么不能发；空串表示可以发。用户要求的提醒不走这里（D56）。"""
        if in_window(now, *self.cfg.quiet_hours):
            return "处在安静时段 %s–%s" % tuple(self.cfg.quiet_hours)
        today = now.strftime("%Y-%m-%d")
        count = self.store.kv_get(f"proactive:{today}", 0)
        cap = self.cfg.proactive_daily_cap
        if count >= cap:
            return f"今天已发 {count} 条，达到上限 {cap}"
        fixed_sent = self.store.db.execute("SELECT COUNT(*) FROM briefs WHERE date = ?", (today,)).fetchone()[0]
        if fixed_sent > 0:
            if not urgent_deadline:
                return f"今天已发固定消息 {fixed_sent} 条，只有截止日、出发提醒和目标告警能占用第 3 条配额"
            reserved_fixed = max(0, 2 - fixed_sent)
            if count + reserved_fixed >= cap:
                return f"第 3 条配额已用完（今天已发 {count} 条，还要给固定消息留 {reserved_fixed} 个位置）"
        return ""

    async def proactive(self, text: str, source: str, *, urgent_deadline: bool = False) -> bool:
        """系统发起的主动消息（heartbeat、截止日、出发提醒）：安静时段不发；第 3 条配额只留给 24 小时内的截止日和出发。

        用户要求的提醒走 user，不受这些限制（D56：12-09 11:30 的提醒就是被这里的配额吞掉的）。
        每一条「不发」都必须留 WARNING：这里过去对这种情况直接 return False，2026-11-30 20:30 的清库
        提醒就是这样无声消失的——cron 隔离会话里有完整输出，用户侧什么都没收到，日志里也没有任何记录。
        """
        now = self.clock.now()
        reason = self.blocked(now, urgent_deadline=urgent_deadline)
        if reason:
            log.warning("主动消息未发送（%s）：%s", source, reason)
            return False
        key = f"proactive:{now:%Y-%m-%d}"
        count = self.store.kv_get(key, 0)
        channel = self.gw.push_channel()
        try:
            await channel.send(text)
        except Exception:
            # 不吞：日志写清原因和原文，计数器不增加（否则会被当成「已发」而永久丢掉）
            log.exception("主动消息发送失败（%s，渠道 %s）：未计入今日配额。内容：%s", source, getattr(channel, "name", "?"), text)
            if not await self._pop_here(text, source, once=text):
                return False
            self.gw.note(f"主动消息 · {source}（手机没收到，先在电脑上弹出）", text)
            if urgent_deadline:                 # 急事要到手机上才算：每小时的检查会再试，电脑上不再弹
                return False
            self.store.kv_set(key, count + 1)   # 别的不重试，电脑上弹出来就算这一条
            return True
        self.store.kv_set(key, count + 1)
        await self._mirror(text, source, channel)
        self.gw.note(f"主动消息 · {source}", text)
        log.info("主动消息已发送（%s，今天第 %d 条，渠道 %s）：%s", source, count + 1,
                 getattr(channel, "name", "?"), text[:120].replace("\n", " "))
        return True

    async def _mirror(self, text: str, source: str, delivered_by):
        """主动消息发到手机之后，给在线的本机客户端同步一份（D55 ⑤）。失败不影响已经发出的消息。"""
        local = self.gw.channels.get("local")
        if local is None or local is delivered_by or not hasattr(local, "mirror"):
            return
        try:
            await local.mirror(text, source, via=getattr(delivered_by, "name", ""))
        except Exception:
            log.exception("同步主动消息到本机客户端失败")
