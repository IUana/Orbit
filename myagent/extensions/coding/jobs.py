"""编码任务的账本（D98）：每件在哪个项目、沙箱里的副本是哪份、排在第几、用了多少、改了什么、合没合。表归这个扩展自己建。

改动的内容放在 PA_HOME/ext_data/coding/<编号>/：base.zip 带进去时的原样，after.zip 拿回来的改动，before.zip 合并时盖掉的原文件。
"""
import json
import shutil
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS coding_jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT NOT NULL, task TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
  rev INTEGER NOT NULL DEFAULT 1, box TEXT NOT NULL DEFAULT '', log TEXT NOT NULL DEFAULT '',
  ask TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT 'local', queued_at REAL NOT NULL DEFAULT 0,
  spent INTEGER NOT NULL DEFAULT 0, budget INTEGER NOT NULL DEFAULT 0, said_json TEXT NOT NULL DEFAULT '[]', keys_json TEXT NOT NULL DEFAULT '{}',
  left_json TEXT NOT NULL DEFAULT '{}', sites_json TEXT NOT NULL DEFAULT '[]', result_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL, touched_at REAL NOT NULL, warned_at REAL
)"""
# ask：最近一次派活的记号，同一次派活重做一遍（程序被强行结束过）时认得出来；origin：从哪个渠道派的；said：用户后来插的话 [{n, text}]；
# keys：这件任务能用、用过的密钥 {名字: {host, max, used}}，不存值；box 以 cloud- 开头的在云端
STATES = {"queued": "排队中", "running": "正在做", "paused": "用量到上限，停下来问你", "stopped": "停在半路", "ready": "等你看过再合", "merging": "正在合",
          "merged": "已合进原项目", "undone": "合过又撤销了", "dropped": "不要了", "expired": "过期删了"}
ACTIVE = ("queued", "running")
HALTED = ("paused", "stopped")          # 停在半路、能接着做的
HELD = (*HALTED, "ready")               # 副本还在、等用户决定的
JSON = ("left", "sites", "result", "said", "keys")
SITES_KV = "coding_sites"               # {项目: [以后都放行的网站]}
KEYS_KV = "coding_keys"                 # {项目: {以后都能用的密钥: 只发给哪个网站}}
CLOUD = "cloud-"


class Jobs:
    def __init__(self, store, clock, home: Path):
        self.store, self.db, self.clock, self.home = store, store.db, clock, home
        cols = [r["name"] for r in self.db.execute("PRAGMA table_info(coding_jobs)")]
        if cols and "said_json" not in cols:        # 第 1 步建的表把状态写死在约束里，加不了新的：搬一遍
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("ALTER TABLE coding_jobs RENAME TO coding_jobs_step1")
                self.db.execute(SCHEMA)
                self.db.execute(f"INSERT INTO coding_jobs({', '.join(cols)}) SELECT {', '.join(cols)} FROM coding_jobs_step1")
                self.db.execute("DROP TABLE coding_jobs_step1")
        elif cols and "keys_json" not in cols:
            with self.db:
                self.db.execute("ALTER TABLE coding_jobs ADD COLUMN keys_json TEXT NOT NULL DEFAULT '{}'")
        with self.db:
            self.db.execute(SCHEMA)

    def folder(self, id_: int) -> Path:
        return self.home / str(int(id_))

    @staticmethod
    def _row(r) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        for k in JSON:
            d[k] = json.loads(d.pop(f"{k}_json"))
        return {**d, "ws": Path(d["workspace"]), "cloud": d["box"].startswith(CLOUD)}

    def get(self, id_: int) -> dict | None:
        return self._row(self.db.execute("SELECT * FROM coding_jobs WHERE id = ?", (int(id_),)).fetchone())

    def asked(self, ask: str) -> dict | None:
        """这一次派活已经记过账的话，是哪一件。"""
        return self._row(self.db.execute("SELECT * FROM coding_jobs WHERE ask = ?", (ask,)).fetchone())

    def next(self) -> dict | None:
        """接下来做哪件：断在半路的先接上，再按排队的先后。"""
        return self._row(self.db.execute("SELECT * FROM coding_jobs WHERE state IN ('running', 'queued') ORDER BY state = 'queued', queued_at, id LIMIT 1").fetchone())

    def ahead(self, job: dict) -> int:
        """排在它前面的还有几件，正在做的也算。"""
        return self.db.execute("SELECT COUNT(*) FROM coding_jobs WHERE id != ? AND (state = 'running' OR state = 'queued' AND (queued_at, id) < (?, ?))",
                               (job["id"], job["queued_at"], job["id"])).fetchone()[0]

    def list(self, *states: str, limit: int = 50) -> "list[dict]":
        return [self._row(r) for r in self.db.execute(
            f"SELECT * FROM coding_jobs WHERE state IN ({','.join('?' * len(states))}) ORDER BY id DESC LIMIT ?", (*states, limit))]

    def add(self, workspace: Path, task: str, box: str, **cols) -> dict:
        now = self.clock.time()
        cols = {"workspace": str(workspace), "task": task, "box": box, "state": "queued", "queued_at": now, "created_at": now, "touched_at": now, **cols}
        with self.db:
            n = self.db.execute(f"INSERT INTO coding_jobs({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", (*cols.values(),)).lastrowid
        return self.get(n)

    def save(self, id_: int, **cols) -> dict:
        if cols.get("state", "ready") not in STATES:
            raise ValueError(cols["state"])
        cols = {(f"{k}_json" if k in JSON else k): json.dumps(v, ensure_ascii=False) if k in JSON else v for k, v in cols.items()}
        cols.setdefault("touched_at", self.clock.time())
        with self.db:
            self.db.execute(f"UPDATE coding_jobs SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?", (*cols.values(), id_))
        return self.get(id_)

    def wipe(self, id_: int):
        """改动的内容删掉，账本那一行留着。"""
        shutil.rmtree(self.folder(id_), ignore_errors=True)

    # ---------- 每个项目以后都放行的网站 ----------
    def sites(self, workspace: Path) -> set[str]:
        return set((self.store.kv_get(SITES_KV) or {}).get(str(workspace), ()))

    def all_sites(self) -> dict[str, "list[str]"]:
        return self.store.kv_get(SITES_KV) or {}

    def keep_site(self, workspace: str, host: str, on: bool = True):
        sites = self.all_sites()
        mine = set(sites.pop(workspace, ())) - {host} | ({host} if on else set())
        with self.db:
            self.store.kv_set(SITES_KV, {**sites, **({workspace: sorted(mine)} if mine else {})})

    # ---------- 每个项目以后都能用的密钥 ----------
    def all_keys(self) -> dict[str, "dict[str, str]"]:
        return self.store.kv_get(KEYS_KV) or {}

    def keep_key(self, workspace: str, name: str, host: str | None):
        keys = self.all_keys()
        mine = {k: v for k, v in keys.pop(workspace, {}).items() if k != name} | ({name: host} if host else {})
        with self.db:
            self.store.kv_set(KEYS_KV, {**keys, **({workspace: mine} if mine else {})})
