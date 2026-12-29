"""没做完的那一轮（D97 第 2 步“接着跑”）：主对话做到一半，程序被强行结束，重启后从断的地方接着做。

在跑的时候记着是哪一轮（kv RUNNING），正常结束就清掉；重启时还在，就是断了，转存成 kv UNFINISHED。怎么接：
- 断在等模型、查资料，或者查得出做没做完的那一步（steps.py），又没隔多久的：自己接着做，先告诉用户一声；
- 断在改文件、跑命令，隔久了，或者接着做了几次又断了的：发卡片问。点按钮、发 /接着做、说一句“接着做刚才那个”都行，留 24 小时。
对话没往下走过，就在日志里原地接着跑，和没断过一样；走过了，就另起一轮，说清楚是哪件事。
"""
import asyncio
import json
import re

from ..session import Session
from ..tools import ToolError, params
from . import cards
from .actions import Action, empty
from .approval import KEEP_SECONDS, call_of, head, summarize
from .channels import Inbound
from .clock import fmt_time
from .steps import asked_at

RUNNING = "active_run"       # {at 从日志第几个事件开始, channel, alive 最后一次确认还活着, tries 接着做过几次, approved 批准过的是哪一条}
UNFINISHED = "unfinished"    # 上面那些，加上 {session, end 日志当时到哪, cut 断在哪个调用上, half 哪里可能只做了一半, steps 表 steps 记到第几行, asked 什么时候问的}
FRESH = 30 * 60              # 半小时内的直接接着处理；再久，用户多半已经换了事情做，先问
MAX_TRIES = 2                # 同一件事重启后最多自动处理几次：万一就是它把程序弄崩的，不能一直重来
BEAT = 30                    # 任务在跑时，隔多少秒记一次“还活着”：重启后靠它知道断了多久


def _asked(session, at: int) -> dict | None:
    """这一轮开头的那句话，是日志里的哪个事件。"""
    return next((e for e in session.events[at:] if e["type"] == "message" and e["message"]["role"] == "user"), None)


class Unfinished:
    def __init__(self, gw):
        self.gw, self.steps, self.approvals = gw, gw.steps, gw.approvals
        self.clock, self.store = gw.clock, gw.memory.store
        self.running: dict | None = None     # 和 kv RUNNING 一样
        self.approvals.began = self.steps.began

    # ---------------- 在跑的时候 ----------------
    def started(self, at: int, channel: str, *, tries: int, approved: int):
        self.running = {"at": at, "channel": channel, "alive": self.clock.time(), "tries": tries, "approved": approved}
        self.store.kv_set(RUNNING, self.running)

    async def beat(self):
        while True:
            await asyncio.sleep(BEAT)
            if self.gw.busy() and self.running:
                self.running["alive"] = self.clock.time()
                self.store.kv_set(RUNNING, self.running)

    def finished(self, *, resumed: bool):
        """这一轮有结果了：做完、出错、用户停下都算。resumed：它就是接着做的那一轮。"""
        self.running = None
        self.store.kv_set(RUNNING, None)
        if resumed:
            self.store.kv_set(UNFINISHED, None)
        self.steps.clear(after=(self.store.kv_get(UNFINISHED) or {}).get("steps", 0))

    def failed(self) -> str:
        """接着做的时候出错了，多半是刚开机、网络还没好：这件事留着，用户随时能再让它接着做。返回告诉用户的那句。"""
        left, main = self.store.kv_get(UNFINISHED), self.gw.main_agent().session
        if left is None:
            return ""
        if self.running["at"] == left["at"] and main.path.name == left["session"]:       # 原地接着跑的：这次又做成的几步也算上
            left |= {"end": len(main.events), "cut": None, "half": "", "steps": self.steps.last()}
        self.store.kv_set(UNFINISHED, {**left, "asked": self.clock.time()})
        self.finished(resumed=False)
        return "\n这件事还留着，发 /接着做 就从断的地方再接着做。"

    # ---------------- 重启后对账 ----------------
    def found(self, session, *, asking: bool) -> str | None:
        """上次有没有断在半路。停在哪存进 UNFINISHED；不用接着做、告诉用户一声就行的，返回要说的话。
        asking：断在等用户批准，点了允许自然会接着做。"""
        run = self.store.kv_get(RUNNING)
        if not run:
            return None
        tries = run.get("tries", 0)
        if (asked := _asked(session, run["at"])) is None:      # 那句话还没写进日志：收件箱或审批里还有，会重新处理
            if left := self.store.kv_get(UNFINISHED):          # 正要接着做，又断了
                self.store.kv_set(UNFINISHED, {**left, "tries": max(tries, left["tries"])})
            self.store.kv_set(RUNNING, None)
            return None
        last = next(e for e in reversed(session.events) if e["type"] == "message")
        if last["message"]["role"] == "assistant" and last["message"].get("content") and not last["message"].get("tool_calls"):
            self.finished(resumed=tries > 0)
            return f"网关刚才重启了一下，上一句的回复可能没来得及发给你，补在这里：\n\n{last['message']['content']}"
        if asking:
            self.finished(resumed=tries > 0)
            return f"网关刚才停了一下，现在又起来了。{self._what(asked)}停在等你批准的那一步，点了允许就接着做。"
        cut = self.steps.cut(session)
        self.store.kv_set(UNFINISHED, {      # 更早那件没做完的不管了，只留最近的一件
            "tries": 0, "approved": 0, "alive": last["ts"], **run, "session": session.path.name, "end": len(session.events), "asked": 0,
            "cut": [asked_at(session), cut[0]["id"]] if cut else None, "half": self._half(session, blind="alive" not in run),
            "steps": self.steps.last()})
        self.store.kv_set(RUNNING, None)
        return None

    def _half(self, session, *, blind: bool) -> str:
        """正好断在一个会改东西、又查不出做没做完的步骤里：说清是哪一步。blind：升级前跑的那一轮，没有记过每一步，只能都算。"""
        call, row = self.steps.cut(session) or (None, None)
        tool = self.gw.tools.get(call["function"]["name"]) if call else None
        if not (self.steps.half(session, self.gw.tools) or blind and tool and not tool.read_only):
            return ""
        if tool and tool.resume and row:
            return self.store.redact_sensitive(tool.resume(json.loads(row["data"])))
        name = call["function"]["name"]
        try:
            name = head({"summary": summarize(name, json.loads(call["function"]["arguments"] or "{}"), getattr(tool, "describe", None))})
        except ValueError:
            pass
        return f"断在这一步：{self.store.redact_sensitive(name)}。它可能没做，也可能只做了一半。"

    # ---------------- 接着做，还是先问 ----------------
    def left(self) -> dict | None:
        """上次没做完、还能接着做的那一轮。"""
        left = self.store.kv_get(UNFINISHED)
        if left and left["asked"] and self.clock.time() - left["asked"] > KEEP_SECONDS:
            return self._drop(left)
        return left

    def due(self) -> bool:
        """马上要接着做：不用问，或者用户已经点了。"""
        left = self.left()
        return bool(left) and not left["asked"]

    def _drop(self, left: dict):
        """不做了：用户说的，或者问了一天没人理。"""
        self.store.kv_set(UNFINISHED, None)
        self.steps.clear(upto=left["steps"])
        if left["approved"] and self.approvals.get(left["approved"])["state"] == "approved":
            self.approvals.finish(left["approved"], "denied")

    def safe(self, left: dict) -> bool:
        """能不能不问就接着做。"""
        return not left["half"] and left["tries"] < MAX_TRIES and self.clock.time() - left["alive"] <= FRESH

    def _what(self, asked: dict) -> str:
        """“哪件事”：用户那句话的开头。"""
        said = self.store.redact_sensitive(asked.get("raw", ""))
        return f"「{said[:60]}{'……' if len(said) > 60 else ''}」" if said else "刚才那件事"

    def _log(self, left: dict) -> Session:
        main = self.gw.main_agent().session
        return main if main.path.name == left["session"] else Session(main.path.with_name(left["session"]), clock=self.clock.time)

    def about(self, left: dict) -> tuple[str, str]:
        """(哪件事, 前面做到哪了)。"""
        session = self._log(left)
        n = sum(e["type"] == "message" and e["message"]["role"] == "tool" and not e.get("interrupted") for e in session.events[left["at"]:left["end"]])
        return self._what(_asked(session, left["at"])), f"前面 {n} 步的结果还在。" if n else ""

    def ask(self) -> tuple[dict, str]:
        """问用户的卡片，和它的文字版。"""
        left = self.left()
        if not left["asked"]:
            self.store.kv_set(UNFINISHED, {**left, "asked": self.clock.time()})
        what, did = self.about(left)
        why = left["half"] or (f"接着做了 {left['tries']} 次，每次网关都停了。" if left["tries"] >= MAX_TRIES else
                               f"它停在 {fmt_time(left['alive'])}，隔得有点久了，先问你一声。")
        body = f"网关停过，{what}没做完。{did}\n{why}"
        value = {"kind": "resume", "session": left["session"], "at": left["at"]}
        return (cards.card("要接着做吗", body, cards.button("接着做", "primary", **value, action="yes"), cards.button("不做了", **value, action="no")),
                body + "\n要接着做，发 /接着做；不做了，发 /接着做 不用。")

    def go(self, channel: str):
        self.gw.inbox.put_nowait(Inbound(channel, "（接着做没做完的那件事）", if_busy="queue", resume=True))

    def choose(self, yes: bool, channel: str | None, *, card: dict | None = None) -> str:
        """用户说接着做还是不做：卡片、/接着做、模型转达的，都走这里。"""
        left = self.left()
        if left is None or card and (card["session"], card["at"]) != (left["session"], left["at"]):
            return "这件事已经处理过了。" if card else "没有做到一半的事。"
        if not left["asked"]:
            return "正要接着做，不用再点。"
        what, _ = self.about(left)
        if not yes:
            self._drop(left)
            self.gw.note("网关重启", f"用户说不接着做{what}了。", aside=True)      # 让模型也知道
            return f"好，不做了：{what}"
        self.store.kv_set(UNFINISHED, {**left, "asked": 0, "alive": self.clock.time()})
        self.go(self.gw.recovery.answer_to(channel))
        return f"好，接着做：{what}" + ("。等现在这一轮结束就开始。" if self.gw.busy() else "")

    def action(self) -> Action:
        def guard(yes: bool = True):
            if not re.search("接着|继续|往下|做完|刚才|重启" if yes else "不|算了|取消", self.gw.last_said()):
                raise ToolError("用户这句话没有说要接着做，先问他。")

        def parse(arg: str) -> dict | None:
            return {"yes": True} if empty(arg) is not None else {"yes": False} if arg.strip() in ("不用", "不用了", "不做了", "取消") else None
        return Action("task_resume", "网关重启前有一件事没做完，用户说“接着做刚才那个”（或者说不做了，yes=false）时用，没有就会告诉你没有。"
                      "程序会在你这条回复之后接着做：用一句话告诉用户就行，不要自己另外重做。",
                      lambda yes=True: self.choose(yes, self.gw.asked_from()), params([], yes="boolean"), "/接着做", parse, auto=True, tool_guard=guard)

    # ---------------- 接着跑 ----------------
    def pick_up(self) -> dict | None:
        """轮到接着做了：→ Gateway._run_main 要的参数。"""
        if (left := self.left()) is None:
            return None
        main = self.gw.main_agent().session
        old = self.gw.needs_reset(main)      # 隔了一天才点的：先换一段新的对话，和用户说一句话时一样
        moved = main.path.name != left["session"] or any(e["type"] == "message" for e in main.events[left["end"]:])
        more = {"tries": left["tries"] + 1, "approved": left["approved"]}
        row = self.approvals.get(left["approved"]) if left["approved"] else None
        approved = [call_of(row)] if row and row["state"] == "approved" else []      # 批准了，还没执行
        if not old and not moved:
            tool = self.gw.tools.get(main.open_calls[0]["function"]["name"]) if main.open_calls else None
            if left["half"] and not (tool and tool.resume):      # 用户看过、让接着做：先查清楚再说，不直接重做
                main.close_calls()
            asked = _asked(main, left["at"])
            return {**more, "text": asked.get("raw", ""), "from_user": "raw" in asked, "since": left["at"], "calls": list(main.open_calls) or approved}
        if old:
            self.gw.rotate("daily")
            main = self.gw.main_agent().session
        text = f"用户让你接着做网关重启前没做完的事：{self.about(left)[0]}。{left['half']}"
        text += "做过的步骤和结果在上文里。" if main.path.name == left["session"] else "那是上一段对话里的事，用 chat_history 看当时做到哪了。"
        calls = approved
        if left["cut"] and (cid := self.steps.agree(left["session"], *left["cut"], self.gw.tools)):      # 它自己存过进度，换个编号带着进度接着做
            at, cut = left["cut"]
            calls = [{**next(c for c in self._log(left).events[at]["message"]["tool_calls"] if c["id"] == cut), "id": cid}]
        text += "断掉的那一步，程序现在接着做，结果就在下面。" if calls else "先查清楚现在到哪一步了，做过的不要重做，再接着往下做。"
        return {**more, "text": f"<resume>{text}</resume>", "from_user": False, "calls": calls}
