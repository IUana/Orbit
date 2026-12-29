"""审批：分级 + 任务级授权，挂在 before_tool 钩子上，循环代码不用改。

和 coding agent 一样：审批是给人确认用的，不是安全边界。真正的边界是路径护栏（文件工具出不了工作区）、
只读工具，以及“定时任务和心跳只能用只读工具”这条硬规则。
档位怎么定见 autonomy.py（D47）。

主对话的审批存在数据库里（表 approvals，D97）：等 5 分钟没人点，这一轮先结束，用户照常聊别的；24 小时内点了，
程序再执行那一步，重启过也一样。编码子 agent 的不留：它的那一轮不能停在半路，没人点就按拒绝。
状态：asking 正等着点 → open 这一轮先结束了，还能点 → approved 点了允许、还没执行 → doing 正在执行 → done；
denied 拒绝或中断了；expired 过了 24 小时。办完就把参数和说明清空，只留编号和结果。
"""
import asyncio
import json
import logging
import secrets
from contextlib import nullcontext
from dataclasses import dataclass, field

from ..agent import CURRENT_CALL, Later
from . import cards
from .clock import fmt_time

log = logging.getLogger("myagent.gateway")
KEEP_SECONDS = 24 * 3600
PREFIX = "approved-"        # 用户事后批准的那一步，在会话日志里的调用编号：PREFIX + 审批编号
WAITING = ("这一步还没有执行，在等用户批准（编号 {n}）。用户 24 小时内点了允许，程序会立刻替你执行，再让你接着往下做。"
           "不要再发起同一个调用，也不要换别的办法绕过去；先把不靠它的部分做完，告诉用户有一步在等批准。")


@dataclass
class ApprovalRequest:
    id: str
    tool: str
    args: dict
    summary: str
    allow_task_grant: bool   # 卡片上是否出现“本任务内总是允许”
    preface: str = ""        # 模型发起调用前说的那句话：不显示流式输出的渠道（飞书）要写进卡片，不然用户看不到
    labels: dict = field(default_factory=dict)      # 换掉默认的按钮文字：{once / task / deny: 文字}
    aside: bool = False      # 后台的活问的，和对话这一轮无关：这一轮结束时别跟着收起来


def summarize(name: str, args: dict, describe=None) -> str:
    text = json.dumps(args, ensure_ascii=False)
    line = f"{name} {text[:600]}{'…' if len(text) > 600 else ''}"
    if describe is not None:
        try:
            head = str(describe(args or {})).strip()
        except Exception:   # 说明只是给人看的，算不出来就只显示参数，不能因此卡住审批
            head = ""
        if head:
            return f"{head}\n{line}"
    return line


def last_words(agent) -> str:
    """这次调用所在的那条 assistant 消息里的正文。"""
    session = getattr(agent, "session", None)
    for e in reversed(getattr(session, "events", None) or []):
        if e.get("type") == "message" and e["message"].get("role") == "assistant":
            return str(e["message"].get("content") or "").strip()
    return ""


class Approvals:
    def __init__(self, timeout: float = 300.0, store=None, clock=None):
        self.timeout = timeout
        self.db, self.clock = store and store.db, clock
        self.span = lambda kind, name: nullcontext()    # 网关换成 tracer.span
        self.closing = False        # 网关正在关：等着点的不算被拒绝，重启后接着等
        self.began = lambda session, tool, args: False   # 接着做重启前那一步：放行过、已经开始了的不再问（steps.py），网关挂上来
        self.on_parked = None       # async (这一条, 发起的渠道, 卡片发出去过没有)：网关把“等你批准”的卡片跟在回复后面

    def hook(self, agent, policy, channel_getter, *, task_grants=False, keep=False):
        """keep：没人点就留着，过后再点也算（主对话）。"""
        granted: set[str] = set()   # 这个 agent（一个任务）生命周期内有效

        async def before_tool(tool, args):
            decision = policy(tool, args, agent)
            decision, reason = decision if isinstance(decision, tuple) else (decision, "")
            if decision == "deny":       # 禁止优先于任务级授权：授权只能免掉“确认”，不能打开“禁止”
                return reason or "定时任务和心跳只能使用只读工具"
            if (keep and (self._begin(tool, args) or self.began(agent.session, tool, args))) or decision == "allow" or tool.name in granted:
                return None
            channel = channel_getter()
            if channel is None:
                return "没有可用的审批渠道，按拒绝处理"
            summary = summarize(tool.name, args, getattr(tool, "describe", None))
            row = self._ask(tool, args, summary, agent, channel) if keep else None
            # 编号不能重复用：手机上几天前的旧卡片还能点，编号从头数的话，会点到现在正等着的另一步（D97）
            req = ApprovalRequest(f"p{row}" if row else f"t{secrets.token_hex(4)}", tool.name, args, summary, task_grants,
                                  preface=last_words(agent))
            shown = not (row and agent.run_state.get("parked"))      # 这一轮已经等过一次、没人在：后面的不再各等 5 分钟
            choice = "timeout"
            if shown:
                with self.span("approval", tool.name) as sp:       # 等用户点头的时间单独记，轨迹里不算成模型慢
                    try:
                        choice = await asyncio.wait_for(channel.ask_approval(req), self.timeout)
                    except TimeoutError:
                        pass
                    except asyncio.CancelledError:                 # 用户中断了这一轮，或者网关在关
                        if row and self.closing:
                            self.park(row)
                        else:
                            self.finish(row, "denied")
                        raise
                    except Exception:                              # 卡片没发出去（比如手机断网）
                        log.exception("审批没有发出去（%s）", tool.name)
                        choice, shown = "gone", False
                    if sp is not None:
                        sp.set_attr("choice", "later" if row and choice in ("timeout", "gone") else choice)
            if choice in ("timeout", "gone") and row:
                agent.run_state["parked"] = True
                self.park(row)
                if self.on_parked:
                    await self.on_parked(self.get(row), channel, shown)
                return Later(WAITING.format(n=row))
            if choice == "timeout":
                return f"{int(self.timeout)} 秒内没有人审批，按拒绝处理"
            if choice == "gone":
                return "审批没有发出去，或者等着点的时候窗口关了，按拒绝处理"
            self.finish(row, "done" if choice in ("once", "task") else "denied")
            if choice == "task" and task_grants:
                granted.add(tool.name)
                return None
            return None if choice in ("once", "task") else "用户拒绝了这次调用"
        return before_tool

    async def ask(self, what: str, summary: str, labels: dict, channel, *, aside: bool = False) -> str:
        """代码要当场问用户一句，不是某个工具调用的审批（比如沙箱要不要放行一个网站）。返回 once / task / deny；
        没人点、发不出去都算 deny。这里没有“本任务内总是允许”那种按工具名放行，task 是什么意思由问的人定。"""
        if channel is None:
            return "deny"
        req = ApprovalRequest(f"t{secrets.token_hex(4)}", what, {}, summary, "task" in labels, labels=labels, aside=aside)
        with self.span("approval", what) as sp:
            try:
                choice = await asyncio.wait_for(channel.ask_approval(req), self.timeout)
            except TimeoutError:
                choice = "timeout"
            except Exception:
                log.exception("没有问成（%s）", what)
                choice = "gone"
            if sp is not None:
                sp.set_attr("choice", choice)
        return choice if choice in ("once", "task") else "deny"

    # ---------- 存着的那些（D97）----------
    def _ask(self, tool, args, summary, agent, channel) -> int:
        """记下要问的这一步。同一步之前问过、还没点的接着用那一条：两张卡片都点了也只执行一次。"""
        now, sent = self.clock.time(), json.dumps(args, ensure_ascii=False, sort_keys=True)
        values = (summary, agent.session.path.name, CURRENT_CALL.get() or "", channel.name, now + KEEP_SECONDS)
        old = next((r for r in self.waiting() if r["tool"] == tool.name and r["args"] == sent), None)
        with self.db:
            if old:
                self.db.execute("UPDATE approvals SET state = 'asking', summary = ?, session = ?, call_id = ?, channel = ?, expires_at = ?"
                                " WHERE id = ?", (*values, old["id"]))
                return old["id"]
            return self.db.execute(
                "INSERT INTO approvals(tool, args, summary, session, call_id, channel, expires_at, created_at, state)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'asking')", (tool.name, sent, *values, now)).lastrowid

    def _begin(self, tool, args) -> bool:
        """现在要执行的，是不是用户事后批准的那一步。工具和参数都要对得上。"""
        cid = CURRENT_CALL.get() or ""
        row = self.get(int(cid.removeprefix(PREFIX))) if cid.startswith(PREFIX) and cid.removeprefix(PREFIX).isdigit() else None
        if row is None or (row["state"], row["tool"], row["args"]) != ("approved", tool.name, json.dumps(args, ensure_ascii=False, sort_keys=True)):
            return False
        self._set(row["id"], "doing")
        return True

    def _set(self, n: int, state: str):
        with self.db:
            self.db.execute("UPDATE approvals SET state = ? WHERE id = ?", (state, n))

    def park(self, n: int):
        """这一轮不等了，过后还能点。"""
        self._set(n, "open")

    def reopen(self, n: int):
        """批准过、一点没做的：再执行时还认得出来。"""
        self._set(n, "approved")

    def finish(self, n: int | None, state: str):
        if n:
            with self.db:
                self.db.execute("UPDATE approvals SET state = ?, args = '', summary = '', answered_at = ? WHERE id = ?", (state, self.clock.time(), n))

    def rows(self, *states: str) -> list[dict]:
        marks = ",".join("?" * len(states))
        return [dict(r) for r in self.db.execute(f"SELECT * FROM approvals WHERE state IN ({marks}) ORDER BY id", states)]

    def get(self, n: int) -> dict | None:
        r = self.db.execute("SELECT * FROM approvals WHERE id = ?", (n,)).fetchone()
        return dict(r) if r else None

    def waiting(self) -> list[dict]:
        """这一轮已经结束、还在等用户点的。过了 24 小时的顺手作废。"""
        out = []
        for r in self.rows("open"):
            if r["expires_at"] <= self.clock.time():
                self.finish(r["id"], "expired")
            else:
                out.append(r)
        return out

    def answer(self, n: int, yes: bool) -> tuple[str, str]:
        """用户过后才点（或者用 /审批）。返回 (approved | denied | 空串：这次点的不算, 给用户看的话)。"""
        row = next((r for r in self.waiting() if r["id"] == n), None)
        if row is None:
            state = (self.get(n) or {}).get("state")
            return "", {None: f"没有编号 {n} 的审批。", "asking": "这一步正等着你在对话里点允许或拒绝。", "approved": "已经允许过了，轮到它就执行。",
                          "expired": "超过 24 小时，已经作废，没有执行。还要做的话再跟我说一遍。"}.get(state, "这一步已经处理过了。")
        if not yes:
            self.finish(n, "denied")
            return "denied", f"好，不做了：{head(row)}"
        self._set(n, "approved")
        return "approved", f"好，现在执行：{head(row)}"

    def settle(self, n: int, *, stopped: bool):
        """批准过的那一步，它的那一轮结束了。没轮到执行的（比如召回时就出错了）放回去，还能再点；用户自己停下的不放回去。"""
        row = self.get(n)
        if row["state"] == "doing":
            self.finish(n, "done")
        elif row["state"] == "approved":
            self.finish(n, "denied") if stopped else self.park(n)


def head(row: dict) -> str:
    return row["summary"].split("\n")[0][:120]


def call_of(row: dict) -> dict:
    """批准了的那一步，写成一次工具调用。"""
    return {"id": f"{PREFIX}{row['id']}", "type": "function", "function": {"name": row["tool"], "arguments": row["args"]}}


def late_card(row: dict) -> tuple[dict, str]:
    """过后还能点的卡片，和它的文字版。"""
    until = fmt_time(row["expires_at"])
    value = {"kind": "approval", "approval_id": f"p{row['id']}"}
    card = cards.card("等你批准", f"```\n{row['summary']}\n```\n点了允许才执行，{until} 之前都能点。",
                      cards.button("允许", "primary", **value, choice="once"), cards.button("拒绝", **value, choice="deny"), template="orange")
    return card, f"有一步在等你批准（编号 {row['id']}，{until} 之前有效）：\n{row['summary']}\n发 /审批 同意 {row['id']} 或 /审批 拒绝 {row['id']}。"
