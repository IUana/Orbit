"""一步做没做完，程序被强行结束之后也查得到（D97 第 2 步，表 steps）。

会话日志只写得出“发起了这个调用、没有结果”，写不出它做到哪了。写工具运行时在这里多记一点：
- 只写数据库的：它写的数据和“做完了 + 结果”一次提交，要么都在，要么都不在。没有记号就是一点没做，可以放心重来；
  有记号就把当时的结果补进日志，不用重做；
- 中间要停下来等别的东西的（比如问模型）：每次停下来之前，写过数据的话记一笔 touched；
- 会动文件、跑命令的（Tool.outside）：动手之前先记 touched。只有 touched、没有做完的，就是可能只做了一半，代码查不出来。
时间长的工具（编码、排行程）还能用 save_step 存下自己的进度，重启后从那里接着做。

只读的工具什么都不记：再查一次就行。一轮结束，这一轮的记录全部删掉；在后台跑的子 agent（Agent.aside）不跟着对话走，它自己跑完才删。
"""
import asyncio
import contextvars
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field

from ..agent import CURRENT_CALL, error_text
from ..tools import External

STEP = contextvars.ContextVar("step", default=None)      # 正在执行的这一步；从它里面另起的后台任务也看得到，所以要看 open
AGAIN = "again-"        # 换了一段对话再接着做的那一步，在会话日志里的调用编号：AGAIN + 这张表里的编号


@dataclass
class Step:
    session: str
    at: int             # 发起它的那条回复是日志里第几个事件：有的模型服务每次都从 call_0 编号，光看编号分不清
    call: str
    tool: object
    args: str
    before: dict = field(default_factory=dict)    # 上次断掉之前存下的进度
    data: dict = field(default_factory=dict)      # 现在的进度：before 加上这次 save_step 存的
    touched: bool = False
    aside: bool = False # 后台子 agent 的
    open: bool = True


def asked_at(session) -> int:
    """最近一次发起工具调用的回复，是日志里第几个事件。"""
    return next((i for i in range(len(session.events) - 1, -1, -1)
                 if session.events[i]["type"] == "message" and session.events[i]["message"]["role"] == "assistant"), 0)


def _sign(args: dict) -> str:
    """参数的指纹：核对“是不是同一步”用，不存原文。"""
    return hashlib.sha256(json.dumps(args, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class Steps:
    def __init__(self, store, clock):
        self.db, self.clock = store.db, clock

    # ---------------- 执行时记 ----------------
    async def run(self, agent, tool, args):
        """执行一步，顺便记下做没做完。Agent.perform 换成它。"""
        if tool.read_only or self.db.holding:
            return await tool.call(**args)
        old = self._row(agent.session, CURRENT_CALL.get() or "")
        before = json.loads(old["data"]) if old else {}
        step = Step(agent.session.path.name, asked_at(agent.session), CURRENT_CALL.get() or "", tool, _sign(args),
                    before, dict(before), touched=tool.outside, aside=getattr(agent, "aside", False))
        token = STEP.set(step)
        try:
            return await (self._outside(step, args) if tool.outside else _Parts(self, step, tool.call(**args)))
        finally:
            step.open = False
            STEP.reset(token)

    async def _outside(self, step, args):
        self._write(step)
        try:
            result = await step.tool.call(**args)
        except Exception as e:
            self._write(step, (error_text(e), True))
            raise
        self._write(step, (result, False))
        return result

    def _write(self, step: Step, result: tuple | None = None):
        text, failed = result or ("", False)
        external = bool(result) and not failed and (step.tool.untrusted or isinstance(text, External))
        with self.db.aside():
            self.db.execute(
                "INSERT INTO steps(session, at, call_id, tool, args, touched, done, result, failed, external, data, aside) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session, at, call_id) DO UPDATE SET touched = excluded.touched, done = excluded.done, result = excluded.result,"
                " failed = excluded.failed, external = excluded.external, data = excluded.data",
                (step.session, step.at, step.call, step.tool.name, step.args, step.touched, result is not None, str(text), failed, external,
                 json.dumps(step.data, ensure_ascii=False), step.aside))

    def _part(self, step: Step, result: tuple | None = None, *, always: bool = False):
        """把攒下的这一段一次提交，该记的一起记上。"""
        db = self.db
        fresh = db.touched and not step.touched
        step.touched = step.touched or db.touched
        try:
            if result is not None or fresh or always:
                self._write(step, result)
        except sqlite3.Error:
            db.release(keep=False)
            raise
        db.release()

    def saved(self) -> dict:
        """现在这一步，上次断掉之前存下的进度。第一次做、或者不在一步里，就是空的。"""
        step = STEP.get()
        return dict(step.before) if step and step.open else {}

    def save(self, **data):
        """存下现在这一步的进度，断了以后从这里接着做。马上提交：它接下来要写自己的日志、文件，进度不能落在后面。"""
        step = STEP.get()
        if not (step and step.open):
            return
        step.data |= data
        if self.db.holding:
            self._part(step, always=True)
            self.db.hold()
        else:
            self._write(step)

    # ---------------- 重启后查 ----------------
    def _row(self, session, call_id: str) -> dict | None:
        if call_id.startswith(AGAIN):           # 换了对话再接着做的：看原来那一行。只有用户点过“接着做”的才算数
            n = call_id.removeprefix(AGAIN)
            own = self.db.execute("SELECT * FROM steps WHERE session = ? AND at = ? AND call_id = ?",
                                  (session.path.name, asked_at(session), call_id)).fetchone()
            r = own or self.db.execute("SELECT * FROM steps WHERE id = ? AND agreed = 1", (int(n) if n.isdigit() else 0,)).fetchone()
        else:
            r = self.db.execute("SELECT * FROM steps WHERE session = ? AND at = ? AND call_id = ?",
                                (session.path.name, asked_at(session), call_id)).fetchone()
        return dict(r) if r else None

    def cut(self, session) -> tuple[dict, dict | None] | None:
        """这段日志停在哪个工具调用上：(调用, 记下的那一行)。没停在工具上就是 None。"""
        call = next(iter(session.open_calls), None)
        return call and (call, self._row(session, call["id"]))

    def fill(self, agent) -> list[dict]:
        """停在的那一步其实做完了：把当时的结果补进日志。返回还没有结果的调用。"""
        call, row = self.cut(agent.session) or (None, None)
        if row and row["done"]:
            agent.record(call, row["result"], bool(row["failed"]), bool(row["external"]), recovered=True)
        return list(agent.session.open_calls)

    def half(self, session, tools: dict) -> dict | None:
        """停在的那一步是不是可能只做了一半，是就返回那个调用。"""
        call, row = self.cut(session) or (None, None)
        if row is None or row["done"] or not row["touched"]:
            return None
        tool = tools.get(row["tool"])
        return None if tool is not None and tool.resume and not tool.resume(json.loads(row["data"])) else call

    def began(self, session, tool, args) -> bool:
        """正要执行的这一步，是不是断之前就已经放行、开始做了：接着做时不用再问一遍。"""
        row = self._row(session, CURRENT_CALL.get() or "")
        return bool(row and row["touched"] and not row["done"] and tool.resume and (row["tool"], row["args"]) == (tool.name, _sign(args)))

    def agree(self, session: str, at: int, call_id: str, tools: dict) -> str | None:
        """用户让接着做，但对话已经往下走了：给那一步一个新编号，让它带着存下的进度在新的一轮里做。
        没存进度的、可能只做了一半又不会接着做的，返回 None。"""
        row = self.db.execute("SELECT id, tool, touched FROM steps WHERE session = ? AND at = ? AND call_id = ? AND done = 0 AND data != '{}'",
                              (session, at, call_id)).fetchone()
        if row is None or row["touched"] and not getattr(tools.get(row["tool"]), "resume", None):
            return None
        with self.db:
            self.db.execute("UPDATE steps SET agreed = 1 WHERE id = ?", (row["id"],))
        return f"{AGAIN}{row['id']}"

    def last(self) -> int:
        """记到第几行了：之后的都是新的一轮记的。"""
        return self.db.execute("SELECT COALESCE(MAX(id), 0) FROM steps").fetchone()[0]

    def clear(self, *, after: int = 0, upto: int | None = None):
        """删掉用不着的：一轮结束，结果都在日志里了。还有一件没做完的等着用户决定时，它那几行（到 upto 为止）留着。"""
        with self.db:
            self.db.execute("DELETE FROM steps WHERE id > ? AND id <= ? AND aside = 0", (after, upto if upto is not None else 1 << 60))

    def clear_aside(self, session: str):
        """一个后台子 agent 跑完了，或者用户不要它接着跑了。"""
        with self.db:
            self.db.execute("DELETE FROM steps WHERE session = ? AND aside = 1", (session,))


class _Parts:
    """把一个工具一段一段地跑：每次停下来等别的东西之前，把这一段写的一次提交。
    同一个事件循环里，两次停下来之间没有别的任务插得进来，所以这一段里写的都是它自己的。"""

    def __init__(self, steps: Steps, step: Step, coro):
        self.steps, self.step, self.coro = steps, step, coro

    def __await__(self):
        go, arg = self.coro.send, None
        while True:
            self.steps.db.hold()
            try:
                waiting = go(arg)
            except StopIteration as e:
                self.steps._part(self.step, (e.value, False))
                return e.value
            except Exception as e:
                self.steps._part(self.step, (error_text(e), True))
                raise
            except asyncio.CancelledError:           # 被中断：已经写好的照样算数
                self.steps._part(self.step)
                raise
            except BaseException:                    # 程序要没了：这一段当没做过
                self.steps.db.release(keep=False)
                raise
            try:
                self.steps._part(self.step)
            except sqlite3.Error:
                self.coro.close()
                raise
            try:
                arg, go = (yield waiting), self.coro.send
            except BaseException as e:
                arg, go = e, self.coro.throw
