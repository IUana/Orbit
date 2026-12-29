"""还照着用户的安排在跑的东西（D100）：定时任务、提醒、目标、规则、画像、Orbit 写的计划文件，加上扩展交的（学习路径、关注话题）。

用户改了主意，follow.py 把它们过一遍。一处（Place）= 给模型看的内容 + 怎么停 + 怎么改；停和改都返回“怎么放回去”，还原时交给 restore。
计划文件只动 Orbit 自己写的、用户没碰过的：每次写完记下指纹，对不上就只给建议。
"""
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from ..session import Session
from ..tools import ToolError
from . import goals, rules
from .scheduler import Job
from .tasks import set_status

BLOCKS = {"user_profile": "画像", "study_profile": "学习画像", "life_profile": "生活画像", "proactive_prefs": "提醒和关注偏好"}
FILES = "agent_files"              # kv：{路径: {hash, at}}，Orbit 写过的笔记文件
LEARNED = "agent_files_learned"    # kv：旧日志翻过了没有
FILE_DAYS, FILE_MAX, FILE_KEEP = 90, 200_000, 80
PLAN_SUFFIXES = {".md", ".txt"}


def digest(data) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8")).hexdigest()[:24]


@dataclass
class Place:
    """key 的冒号前面是哪一类，还原时按它找；text 是模型能看到、能改的原文。stop(为什么) / write(新的全文) → 放回去要用的数据。"""
    key: str
    what: str
    title: str
    text: str
    stop: Callable[[str], dict] | None = None
    write: Callable[[str], dict] | None = None
    stop_word: str = "停掉"
    fits: Callable[[str], bool] = lambda new: True      # 这样改行不行
    hands_off: str = ""                                 # 不能替用户动的原因：只给建议

    def mark(self) -> str:
        return digest(self.text)

    @property
    def name(self) -> str:
        return f"{self.what}「{self.title}」" if self.title else self.what


# ---------------- 底座自己的 ----------------
def inventory(gw) -> list[Place]:
    store = gw.memory.store
    return [*_jobs(gw), *_goals(store, gw.clock), *_lines(store), *_rules(store, gw.clock), *_files(gw), *gw.ext.flat("running")]


def _job_text(job: Job) -> str:
    """名字照抄内容开头的提醒只给内容：同一句话出现两遍，就说不清改的是哪一处。"""
    return job.prompt if job.name.rstrip("….") in job.prompt else f"{job.name}\n{job.prompt}"


def _jobs(gw):
    for job in [j for j in gw.scheduler.jobs.values() if not j.builtin and j.enabled]:
        def stop(_why, job=job):
            data = asdict(job)
            gw.reminders.remove(job.id)
            return {"job": data}

        def write(new, job=job):
            was, both = {"name": job.name, "prompt": job.prompt}, job.name.rstrip("….") not in job.prompt
            name, _, prompt = new.partition("\n") if both else (new[:len(job.name.rstrip("…."))], "", new)
            job.name, job.prompt = name.strip() or job.name, prompt
            gw.reminders.add(job)                       # 时间没变：重新登记一次，提醒记录里的文字才会跟着换
            return {"was": was, "now": {"name": job.name, "prompt": job.prompt}}
        yield Place(f"job:{job.id}", "提醒" if job.handler == "reminder" else "定时任务", job.name[:40], _job_text(job), stop, write,
                    fits=lambda new: bool(new.strip()))


def _goals(store, clock):
    tz = clock.now().tzinfo
    for g in [g for g in goals.live_goals(store) if g["status"] == "active"]:
        day = f"{datetime.fromtimestamp(g['deadline'], tz):%Y-%m-%d}" if g["deadline"] else ""

        def new_day(new, g=g):
            head, _, tail = new.partition("\n截止：")
            return goals.parse_deadline(tail, clock) if head == g["goal"] else None

        def fits(new, new_day=new_day):
            try:
                return new_day(new) is not None
            except ToolError:
                return False

        def write(new, g=g, new_day=new_day):
            goals.set_deadline(store, clock, g["id"], new_day(new))
            return {"deadline": g["deadline"]}
        yield Place(f"task:{g['id']}", "目标", g["goal"], g["goal"] + (f"\n截止：{day}" if day else ""),
                    lambda _why, g=g: goals.pause(store, clock, g["id"]) and {"status": "active"}, write if day else None, "暂停", fits)


def _lines(store):
    """画像一行算一处。近期重心不在这里：那是重点清单。"""
    for label, what in BLOCKS.items():
        block = store.block(label) or {"value": "", "limit_chars": 0}
        for line in {t for t in block["value"].splitlines() if len(t.strip()) >= 4}:
            def put(new, label=label, line=line):
                rows = store.block(label)["value"].splitlines()
                at = rows.index(line)
                rows[at:at + 1] = [new] if new.strip() else []
                store.set_block(label, "\n".join(rows), actor="user", op="FOLLOW")
                return {"block": label, "at": at, "old": line, "new": new if new.strip() else ""}
            room = block["limit_chars"] - len(block["value"]) + len(line)
            yield Place(f"line:{label}:{digest(line)[:10]}", what, "", line, lambda _why, put=put: put(""), put, "删掉这一行",
                        lambda new, room=room, line=line: len(new) <= max(room, len(line)))


def _rules(store, clock):
    for r in rules.current(store):
        yield Place(f"rule:{r['id']}", "规则", "", rules.describe(r), lambda _why, r=r: rules.turn_off(store, clock, r["id"]) and {"rule": r["id"]}, None, "不再照做")


# ---------------- 计划文件 ----------------
class FileBook:
    """write_note 写完一个文件，记下它当时的样子：以后认得出用户改没改过。"""

    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def known(self) -> dict:
        return self.store.kv_get(FILES) or {}

    def mine(self, path: Path) -> bool:
        """agent 写的，用户没碰过。"""
        was = self.known().get(str(path))
        return bool(was) and path.is_file() and digest(path.read_bytes()) == was["hash"]

    def wrote(self, path: Path, *, at: float | None = None):
        known = {**self.known(), str(path): {"hash": digest(path.read_bytes()), "at": at or self.clock.time()}}
        self.store.kv_set(FILES, dict(sorted(known.items(), key=lambda kv: -kv[1]["at"])[:FILE_KEEP]))


def learn_files(book: FileBook, sessions: Path):
    """有这本账之前写的文件：照会话日志把当时写的内容重放一遍，和现在的文件一字不差的才认。只做一次。"""
    if book.store.kv_get(LEARNED):
        return
    calls = []
    for log in sorted(sessions.rglob("*.jsonl")) if sessions.is_dir() else []:
        asked = {}
        for e in Session(log).events:
            m = e.get("message") or {}
            for c in m.get("tool_calls") or []:
                if c["function"]["name"] == "write_note":
                    asked[c["id"]] = (e["ts"], c["function"]["arguments"])
            if m.get("role") == "tool" and m.get("tool_call_id") in asked:
                calls.append((*asked[m["tool_call_id"]], str(m.get("content") or "").split("\n")[0]))
    text, when = {}, {}
    for ts, args, said in sorted(calls):
        done = re.match(r"已(追加到|写入) (.+)$", said)
        try:
            new = json.loads(args)["content"]
        except (ValueError, KeyError, TypeError):
            continue
        if done and (done[1] == "写入" or text.get(done[2]) is not None):
            text[done[2]] = ("" if done[1] == "写入" else text[done[2]]) + new + ("" if new.endswith("\n") else "\n")
            when[done[2]] = ts
        elif done:
            text[done[2]] = None                # 往一个来历不明的文件后面加的：说不准前面是谁写的
    book.store.kv_set(LEARNED, True)
    for name, was in text.items():
        path = Path(name)
        try:
            if was is not None and name not in book.known() and path.is_file() and path.read_text(encoding="utf-8") == was:
                book.wrote(path, at=when[name])
        except (OSError, UnicodeDecodeError):
            continue


def _files(gw):
    store, clock, folder = gw.memory.store, gw.clock, gw.cfg.notes_write_dir
    if not folder:
        return
    book = FileBook(store, clock)
    learn_files(book, gw.cfg.home / "sessions")
    for name, known in book.known().items():
        path = Path(name)
        if known["at"] < clock.time() - FILE_DAYS * 86400 or path.suffix.lower() not in PLAN_SUFFIXES or not path.is_file() or path.stat().st_size > FILE_MAX:
            continue
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        mine = book.mine(path) and path.resolve().is_relative_to(folder.resolve())

        def write(new, path=path, raw=raw):
            keep = gw.cfg.home / "backups" / "notes" / f"{digest(raw)[:8]}-{path.name}"
            keep.parent.mkdir(parents=True, exist_ok=True)
            keep.write_bytes(raw)                       # 先存原样再动
            path.write_bytes(new.encode("utf-8"))
            book.wrote(path)
            return {"path": str(path), "backup": str(keep), "hash": digest(path.read_bytes())}
        yield Place(f"file:{path}", "计划文件", path.name, text, lambda why, write=write, text=text: write(f"> {why}\n\n{text}"), write, "在开头标上不照它做了",
                    lambda new: bool(new.strip()), "" if mine else "这个文件你自己改过，我不动它")


# ---------------- 放回去 ----------------
def restore(gw, key: str, data: dict):
    """把停掉、改掉的一处放回原样。后来又动过的不放，抛 ToolError 说明。"""
    store, kind = gw.memory.store, key.partition(":")[0]
    if fn := RESTORE.get(kind):
        if fn(gw, key.partition(":")[2], data) is not False:
            return
    if not gw.ext.collect("restore", key, data):
        raise ToolError("管它的功能现在关着，打开之后再还原")


def _put_job(gw, job_id, data):
    if "job" in data:
        try:
            gw.reminders.add(Job(**{**data["job"], "next_run": None}))
        except ValueError:
            raise ToolError("它定的时间已经过了")
        return
    job = gw.scheduler.jobs.get(job_id)
    if job is None or {"name": job.name, "prompt": job.prompt} != data["now"]:
        raise ToolError("后来又改过，没有动")
    job.name, job.prompt = data["was"]["name"], data["was"]["prompt"]
    gw.reminders.add(job)


def _put_goal(gw, goal_id, data):
    """目标是底座的；同样用任务表的学习路径由扩展自己放回去。"""
    store = gw.memory.store
    if goal_id not in {g["id"] for g in goals.live_goals(store)}:
        return False
    if "deadline" in data:
        goals.set_deadline(store, gw.clock, goal_id, data["deadline"])
    else:
        set_status(store, gw.clock, goal_id, "active")


def _put_line(gw, _, data):
    store = gw.memory.store
    block = store.block(data["block"])
    rows = block["value"].splitlines()
    if data["new"]:
        if data["new"] not in rows:
            raise ToolError("后来又改过，没有动")
        rows[rows.index(data["new"])] = data["old"]
    else:
        rows.insert(min(data["at"], len(rows)), data["old"])
    if len("\n".join(rows)) > max(block["limit_chars"], len(block["value"])):
        raise ToolError("那一块画像现在写满了，放不回去")
    store.set_block(data["block"], "\n".join(rows), actor="user", op="FOLLOW")


def _put_file(gw, _, data):
    path = Path(data["path"])
    if not path.is_file() or digest(path.read_bytes()) != data["hash"]:
        raise ToolError(f"后来又改过，没有动；原来的内容存在 {data['backup']}")
    path.write_bytes(Path(data["backup"]).read_bytes())
    FileBook(gw.memory.store, gw.clock).wrote(path)


RESTORE = {"job": _put_job, "task": _put_goal, "line": _put_line, "file": _put_file,
           "rule": lambda gw, _, data: rules.turn_on(gw.memory.store, data["rule"]) and None}
