"""收件箱落盘（D97）：用户的每句话先存进数据库再处理，程序被强行结束也不会丢。

一条消息的状态：
- waiting：收到了，还没轮到（排在队里、等这一轮结束、刚插进来还没写进会话日志）；
- doing：一条斜杠命令正在执行。命令不会重做：不知道它做到了哪一步；
- asked：重启时已经过了很久，问过用户还要不要处理；
- done：话已经写进会话日志，或者命令执行完了。原文立刻从这里抹掉，只有日志里那一份（不然“彻底删除”记忆时会漏掉它）。

编号会跟着这句话写进会话日志（inbox 字段）。日志和这张表对不上时以日志为准：写进去了就不再处理第二遍。
"""
import logging

from .channels import Inbound

log = logging.getLogger("myagent.gateway")
KEEP_DAYS = 7          # done 的行留几天：渠道重复投递同一条消息时，靠 source_id 认出来


class Mailbox:
    def __init__(self, store, clock):
        self.db, self.clock = store.db, clock

    def put(self, item: Inbound) -> bool:
        """存一条，编号写回 item.id。渠道重复投递的（source_id 见过）返回 False。"""
        with self.db:
            cur = self.db.execute(
                "INSERT INTO mailbox(channel, text, if_busy, ref, source_id, received_at, state) VALUES (?, ?, ?, ?, ?, ?, 'waiting')"
                " ON CONFLICT DO NOTHING",
                (item.channel, item.text, item.if_busy, item.ref, item.source_id or None, self.clock.time()))
        if cur.rowcount == 0:
            return False
        item.id = cur.lastrowid
        return True

    def _set(self, mid: int, state: str, more: str = ""):
        if mid:             # 0：没有经过收件箱（系统自己发起的、测试里直接调 handle 的）
            with self.db:
                self.db.execute(f"UPDATE mailbox SET state = ?{more} WHERE id = ? AND state != 'done'", (state, mid))

    def doing(self, mid: int):
        self._set(mid, "doing")

    def asked(self, mid: int):
        self._set(mid, "asked")

    def done(self, mid: int):
        self._set(mid, "done", ", text = '', ref = ''")

    def retry(self, mid: int):
        self._set(mid, "waiting", ", tries = tries + 1")

    def rows(self, *states: str) -> list[dict]:
        marks = ",".join("?" * len(states))
        return [dict(r) for r in self.db.execute(f"SELECT * FROM mailbox WHERE state IN ({marks}) ORDER BY id", states)]

    def get(self, mid: int) -> dict | None:
        r = self.db.execute("SELECT * FROM mailbox WHERE id = ?", (mid,)).fetchone()
        return dict(r) if r else None

    def purge(self):
        """处理完的过几天删掉；问过、用户一直没理的也一样（那句话当时已经原样给用户看过了）。"""
        with self.db:
            self.db.execute("DELETE FROM mailbox WHERE state IN ('done', 'asked') AND received_at < ?",
                            (self.clock.time() - KEEP_DAYS * 86400,))
