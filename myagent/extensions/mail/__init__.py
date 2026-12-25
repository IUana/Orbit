"""邮件扩展（D18 / D61）：早报里的邮件待办，以及邮件里写明的截止日——进今日计划、晚间提醒和 24 小时内的紧急提醒。

原文只进隔离分读器；邮箱只读打开。截止日存在 reminders 候选池，不写 facts（不变量 7）。
"""
import logging
from functools import partial

from ...personal.clock import fmt_time
from ...personal.daily.quarantine import ingest
from . import deadlines
from .imap import fetch_unread_mails

log = logging.getLogger("myagent.mail")
WINDOW_HOURS = 24      # 早报只提过去 24 小时内收到的邮件（每天一封早报，正好接上）


def register(orbit):
    m = Mail(orbit)
    orbit.on("agenda", m.agenda)
    orbit.on("plan", m.plan, order=10)            # 有截止日的排最前
    orbit.on("evening", m.evening, order=110)
    orbit.on("urgent", m.urgent, order=10)


class Mail:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock = orbit, orbit.store, orbit.clock

    async def _fetch(self, since: float) -> list[dict]:
        if "raw_items" in self.orbit.opts:       # 测试注入
            return [r for r in self.orbit.opts["raw_items"] or [] if r["source"] == "mail"]
        account = [self.orbit.setting(k) for k in ("MAIL_IMAP_HOST", "MAIL_USER", "MAIL_PASS")]
        if not (self.orbit.online and all(account)):
            return []
        try:
            return await fetch_unread_mails(*account, since=since)
        except Exception as e:
            log.warning("mail fetch failed: %r", e)
            return []

    async def agenda(self) -> list[str]:
        """早报“今日日程与待办”里的邮件：要处理的或者写了截止日的。"""
        since = self.clock.time() - WINDOW_HOURS * 3600
        mails = await ingest(self.store, self.orbit.quarantine_llm, self.clock, await self._fetch(since),
                             on_new=deadlines.saver(self.store, self.clock))
        deadlines.ignore_undated_mail_reminders(self.store, self.clock.now())
        lines = []
        for m in deadlines.mail_to_brief(self.store, mails, since):
            q = m.get("quarantined_json") or {}
            if q.get("action_needed") or q.get("due_date"):
                due = f"（截止 {q['due_date']}）" if q.get("due_date") else ""
                lines.append(f"- [邮件待办] {m['title']}{due}：{q.get('summary', '')}")
        return lines

    def _due_within(self, hours: float) -> list[dict]:
        """还没过、这么多小时内到期的截止日（已经过了的不再提：以前少了下界，过期的天天出现）。"""
        now = self.clock.time()
        return [r for r in self.store.list_reminders(status="open") if now <= float(r["due_at"]) <= now + hours * 3600]

    def plan(self) -> list[dict]:
        return [{"kind": "deadline", "title": r["text"], "detail": f"截止时间 {fmt_time(float(r['due_at']))}", "ref_id": r["id"]}
                for r in self._due_within(48)]

    def evening(self) -> str | None:
        rows = self._due_within(24)
        return "\n".join(["**⏰ 24 小时内截止提醒**", *(f"- {r['text']}（{fmt_time(float(r['due_at']))}）" for r in rows)]) if rows else None

    def urgent(self) -> list[dict]:
        out = []
        for r in self._due_within(24):
            key = f"alerted_reminder:{r['id']}"
            if self.store.kv_get(key):
                continue
            if deadlines.is_junk(self.store, r):   # 推销 / 续费 / 钓鱼邮件不算紧急截止（D56 ⑤ / D62）
                self.store.update_reminder_status(r["id"], "ignored")
                log.info("截止日候选 %s 像推销邮件，已忽略：%s", r["id"], r["text"][:60])
                continue
            out.append({"source": "deadline", "sent": partial(self.store.kv_set, key, True),
                        "text": f"⏰ 24小时内截止提醒：{r['text']}（截止 {fmt_time(float(r['due_at']))}）"})
        return out
