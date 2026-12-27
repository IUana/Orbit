"""邀约的存取。表归这个扩展自己建。

朋友的原文（raw）和这次的行踪只存在这里，不进长期记忆；办完 30 天后原文清空，用户也可以随时整条删掉（真的删）。
"""
import json
from datetime import date, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS invites(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  stage TEXT NOT NULL CHECK(stage IN ('asking', 'deciding', 'waiting', 'settled', 'declined', 'cancelled', 'expired', 'done')),
  who TEXT NOT NULL DEFAULT '', day TEXT, raw TEXT, data TEXT NOT NULL DEFAULT '{}',
  rev INTEGER NOT NULL DEFAULT 0, asked INTEGER NOT NULL DEFAULT 0, rec TEXT, chosen TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, closed_at REAL
);
"""
STAGES = {"asking": "等你补充", "deciding": "等你决定", "waiting": "等朋友回话", "settled": "已定", "declined": "已婉拒", "cancelled": "已取消",
          "expired": "日子已过", "done": "已完成"}
UNSETTLED = ("asking", "deciding", "waiting")
OPEN = (*UNSETTLED, "settled")
KEEP_RAW_DAYS = 30


class Book:
    def __init__(self, store, clock):
        self.store, self.db, self.clock = store, store.db, clock
        self._add_stages()
        self.db.executescript(SCHEMA)

    def _add_stages(self):
        """第 1 步建的表不认“已定”和“已完成”。CHECK 改不了，只能重建；放在一个事务里，出错就回到原样。"""
        row = self.db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'invites'").fetchone()
        if row is None or "'settled'" in row["sql"]:
            return
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("ALTER TABLE invites RENAME TO invites_step1")
            self.db.execute(SCHEMA)
            self.db.execute("INSERT INTO invites SELECT * FROM invites_step1")
            self.db.execute("DROP TABLE invites_step1")

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        return {**d, "data": json.loads(d["data"]), "day": date.fromisoformat(d["day"]) if d["day"] else None, "label": STAGES[d["stage"]]}

    def get(self, id_: int) -> dict | None:
        r = self.db.execute("SELECT * FROM invites WHERE id = ?", (int(id_),)).fetchone()
        return self._row(r) if r else None

    def list(self, *stages: str) -> list[dict]:
        stages = stages or OPEN
        return [self._row(r) for r in self.db.execute(
            f"SELECT * FROM invites WHERE stage IN ({','.join('?' * len(stages))}) ORDER BY COALESCE(day, '9999'), id", stages)]

    def recent(self, days: float) -> "list[dict]":       # 类里的 list 是上面那个方法
        """最近办完的。"""
        return [x for x in self.list("done") if x["closed_at"] >= self.clock.time() - days * 86400]

    def add(self, *, raw: str | None = None) -> int:
        now = self.clock.time()
        if raw and self.store.check_write(raw):           # 原文里有密钥、证件号这类：照样算，但不存
            raw = None
        with self.db:
            return self.db.execute("INSERT INTO invites(stage, raw, created_at, updated_at) VALUES ('asking', ?, ?, ?)", (raw, now, now)).lastrowid

    def save(self, id_: int, **cols):
        """改几列。data 整份换；day 收 date。"""
        if "data" in cols:
            cols["data"] = json.dumps(cols["data"], ensure_ascii=False)
        if cols.get("day"):
            cols["day"] = cols["day"].isoformat()
        cols["updated_at"] = self.clock.time()
        if "stage" in cols:
            cols["closed_at"] = None if cols["stage"] in OPEN else cols["updated_at"]
        with self.db:
            self.db.execute(f"UPDATE invites SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?", (*cols.values(), id_))

    def patch(self, id_: int, **fields):
        """只改 data 里的几项，按库里最新的那份改：后台排行程时用户可能已经动过别的。"""
        inv = self.get(id_)
        if inv is not None:
            self.save(id_, data={**inv["data"], **fields})

    def delete(self, id_: int) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM invites WHERE id = ?", (id_,)).rowcount > 0

    def tidy(self):
        """日子过了的收起来：没定的算过期，定了的算完成（住几晚的等回来那天过了）。办完 30 天的清掉原文。
        开机和每次用到时跑，不另设定时任务。"""
        now, day = self.clock.time(), self.clock.now().date()
        for x in self.list("settled"):
            if x["day"] + timedelta(days=(x["data"].get("picked") or {}).get("nights") or 0) < day:
                self.save(x["id"], stage="done")
        with self.db:
            self.db.execute(f"UPDATE invites SET stage = 'expired', closed_at = ? WHERE day < ? AND stage IN ({','.join('?' * len(UNSETTLED))})",
                            (now, day.isoformat(), *UNSETTLED))
            self.db.execute("UPDATE invites SET raw = NULL WHERE raw IS NOT NULL AND closed_at < ?", (now - KEEP_RAW_DAYS * 86400,))
